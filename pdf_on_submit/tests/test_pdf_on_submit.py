# Copyright (c) 2023, Raffael Meyer and contributors
# For license information, please see license.txt

import json
import sys
from io import BytesIO
from types import ModuleType
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from pypdf import PdfWriter

from pdf_on_submit.attach_pdf import attach_einvoice_xml, get_pdf_data, save_and_attach
from pdf_on_submit.utils import extend_boot_info, get_print_details

TEST_DOCTYPE = "Test Submittable DocType"


class TestPDFOnSubmit(IntegrationTestCase):
	def setUp(self) -> None:
		create_submittable_doctype(TEST_DOCTYPE)

	def tearDown(self) -> None:
		frappe.db.rollback()

	def test_pdf_on_submit(self):
		settings = frappe.get_single("PDF on Submit Settings")
		settings.append("enabled_for", {"document_type": TEST_DOCTYPE})
		settings.create_pdf_in_background = 0
		settings.save()

		doc = frappe.new_doc(TEST_DOCTYPE)
		doc.title = "Test PDF on Submit"
		doc.save()
		doc.submit()

		attached_file = frappe.db.exists(
			"File", {"attached_to_doctype": TEST_DOCTYPE, "attached_to_name": doc.name}
		)

		self.assertIsNotNone(attached_file)

		file = frappe.get_doc("File", attached_file)
		file_name: str = file.get("file_name", "")

		self.assertIsNotNone(file_name)
		self.assertTrue(file_name.startswith(doc.name))
		self.assertTrue(file_name.endswith("pdf"))


def create_submittable_doctype(name: str):
	frappe.delete_doc_if_exists("DocType", name)

	submittable_doctype = frappe.new_doc("DocType")
	submittable_doctype.module = "Custom"
	submittable_doctype.custom = 1
	submittable_doctype.name = name
	submittable_doctype.is_submittable = 1
	submittable_doctype.append(
		"fields",
		{
			"fieldname": "title",
			"fieldtype": "Data",
			"label": "Title",
		},
	)
	submittable_doctype.append(
		"fields",
		{
			"fieldname": "letter_head",
			"fieldtype": "Data",
			"label": "Letter Head",
		},
	)
	submittable_doctype.append(
		"fields",
		{
			"fieldname": "is_return",
			"fieldtype": "Check",
			"label": "Is Return",
		},
	)
	submittable_doctype.append(
		"fields",
		{
			"fieldname": "pdf_file",
			"fieldtype": "Attach",
			"label": "PDF File",
			"read_only": 1,
			"no_copy": 1,
		},
	)
	submittable_doctype.save()


def blank_pdf(width=72) -> bytes:
	writer = PdfWriter()
	writer.add_blank_page(width=width, height=72)
	buffer = BytesIO()
	writer.write(buffer)
	return buffer.getvalue()


class TestAttachToField(IntegrationTestCase):
	def setUp(self) -> None:
		create_submittable_doctype(TEST_DOCTYPE)
		self.settings = frappe.get_single("PDF on Submit Settings")
		self.settings.create_pdf_in_background = 0

	def tearDown(self) -> None:
		frappe.db.rollback()

	def add_row(self, is_return=None, print_format=None):
		filters = [] if is_return is None else [[TEST_DOCTYPE, "is_return", "=", is_return]]
		self.settings.append(
			"enabled_for",
			{
				"document_type": TEST_DOCTYPE,
				"attach_to_field": "pdf_file",
				"filters": json.dumps(filters),
				"print_format": print_format,
			},
		)

	def new_doc(self, is_return):
		doc = frappe.new_doc(TEST_DOCTYPE)
		doc.title = "Test Attach To Field"
		doc.is_return = is_return
		doc.save()
		return doc

	def test_exclusive_filters_attach_to_same_field(self):
		self.add_row(is_return=0, print_format="Test Invoice")
		self.add_row(is_return=1, print_format="Test Credit Note")
		self.settings.flags.ignore_links = True
		self.settings.save()

		for is_return, expected_format in [(0, "Test Invoice"), (1, "Test Credit Note")]:
			with self.subTest(is_return=is_return):
				doc = self.new_doc(is_return=is_return)
				with patch("pdf_on_submit.attach_pdf.get_pdf_data", return_value=blank_pdf()) as render:
					doc.submit()
				render.assert_called_once_with(TEST_DOCTYPE, doc.name, expected_format, None)

				file_url = doc.reload().pdf_file
				self.assertTrue(file_url)
				self.assertEqual(
					frappe.get_all(
						"File",
						filters={"attached_to_doctype": TEST_DOCTYPE, "attached_to_name": doc.name},
						pluck="file_url",
					),
					[file_url],
				)

	def test_first_matching_row_sets_attach_field(self):
		self.add_row(is_return=1)
		self.add_row()
		self.settings.save()

		doc = self.new_doc(is_return=1)
		first_pdf, second_pdf = blank_pdf(width=72), blank_pdf(width=144)
		with patch("pdf_on_submit.attach_pdf.get_pdf_data", side_effect=[first_pdf, second_pdf]):
			doc.submit()

		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": TEST_DOCTYPE, "attached_to_name": doc.name},
			fields=["name", "file_url", "attached_to_field"],
		)
		self.assertEqual(len(files), 2)

		files_in_field = [file for file in files if file.attached_to_field == "pdf_file"]
		self.assertEqual(len(files_in_field), 1)
		self.assertEqual(frappe.db.get_value(TEST_DOCTYPE, doc.name, "pdf_file"), files_in_field[0].file_url)
		self.assertEqual(frappe.get_doc("File", files_in_field[0].name).get_content(), first_pdf)


class TestSaveAndAttach(IntegrationTestCase):
	def test_locks_document_before_saving_file(self):
		def check_lock():
			with self.secondary_connection():
				self.assertIsNone(frappe.db.get_value("User", "Guest", for_update=True, skip_locked=True))

		with (
			self.primary_connection(),
			patch("frappe.core.doctype.file.file.File.save", side_effect=check_lock) as save,
		):
			save_and_attach(blank_pdf(), "User", "Guest", "Home")
			save.assert_called_once()


class TestGetPrintDetails(IntegrationTestCase):
	def setUp(self) -> None:
		create_submittable_doctype(TEST_DOCTYPE)
		self.settings = frappe.get_single("PDF on Submit Settings")
		self.settings.save()

		self.doc = frappe.new_doc(TEST_DOCTYPE)
		self.doc.title = "Test Get Print Details"
		self.doc.save()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def test_rejects_without_print_permission(self):
		with patch("frappe.has_permission", return_value=False):
			with self.assertRaises(frappe.ValidationError):
				get_print_details(TEST_DOCTYPE, self.doc.name)

	def test_returns_standard_when_no_match(self):
		results = get_print_details(TEST_DOCTYPE, self.doc.name)
		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["print_format"], "Standard")
		self.assertIsNone(results[0]["letter_head"])

	def test_returns_matched_config_print_format(self):
		# Use a non-default value so the assertion proves the override ran.
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "Custom Format", "letter_head": ""},
		)
		self.settings.flags.ignore_links = True
		self.settings.save()
		results = get_print_details(TEST_DOCTYPE, self.doc.name)
		self.assertEqual(results[0]["print_format"], "Custom Format")

	def test_returns_matched_config_letter_head(self):
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "", "letter_head": "Custom Letter Head"},
		)
		self.settings.flags.ignore_links = True
		self.settings.save()
		results = get_print_details(TEST_DOCTYPE, self.doc.name)
		self.assertEqual(results[0]["letter_head"], "Custom Letter Head")

	def test_letter_head_falls_back_to_doc(self):
		self.doc.letter_head = "Test Letter Head"
		self.doc.save()
		with patch("pdf_on_submit.utils.iter_matching_enabled_doctypes", return_value=iter([])):
			results = get_print_details(TEST_DOCTYPE, self.doc.name)
		self.assertEqual(results[0]["letter_head"], "Test Letter Head")

	def test_returns_one_entry_per_matching_row(self):
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "Format A", "letter_head": ""},
		)
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "Format B", "letter_head": ""},
		)
		self.settings.flags.ignore_links = True
		self.settings.save()
		results = get_print_details(TEST_DOCTYPE, self.doc.name)
		self.assertEqual([r["print_format"] for r in results], ["Format A", "Format B"])


class TestExtendBootInfo(IntegrationTestCase):
	def setUp(self) -> None:
		create_submittable_doctype(TEST_DOCTYPE)
		self.settings = frappe.get_single("PDF on Submit Settings")
		self.settings.show_pdf_button = 1
		self.settings.append("enabled_for", {"document_type": TEST_DOCTYPE})
		self.settings.save()

	def tearDown(self) -> None:
		frappe.db.rollback()

	def test_boot_info_includes_enabled_doctype(self):
		bootinfo = frappe._dict()
		extend_boot_info(bootinfo)
		self.assertEqual(bootinfo.pdf_on_submit.show_pdf_button, 1)
		self.assertIn(TEST_DOCTYPE, bootinfo.pdf_on_submit.enabled_doctypes)

	def test_boot_info_show_pdf_button_reflects_setting(self):
		self.settings.show_pdf_button = 0
		self.settings.save()
		bootinfo = frappe._dict()
		extend_boot_info(bootinfo)
		self.assertEqual(bootinfo.pdf_on_submit.show_pdf_button, 0)
		self.assertEqual(bootinfo.pdf_on_submit.enabled_doctypes, [])

	def test_boot_info_deduplicates_enabled_doctypes(self):
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "Format A", "letter_head": ""},
		)
		self.settings.append(
			"enabled_for",
			{"document_type": TEST_DOCTYPE, "print_format": "Format B", "letter_head": ""},
		)
		self.settings.flags.ignore_links = True
		self.settings.save()
		bootinfo = frappe._dict()
		extend_boot_info(bootinfo)
		self.assertEqual(bootinfo.pdf_on_submit.enabled_doctypes, [TEST_DOCTYPE])


class TestGetPDFData(IntegrationTestCase):
	def test_renders_with_the_print_format_pdf_generator(self):
		# frappe.get_print(as_pdf=True) picks the generator configured on the print
		# format (for example Chrome); frappe.utils.pdf.get_pdf always uses wkhtmltopdf.
		with (
			patch("frappe.get_print", return_value=b"%PDF-1.7") as get_print,
			patch("frappe.utils.pdf.get_pdf") as get_pdf,
		):
			pdf = get_pdf_data("Sales Invoice", "SINV-0001", "Standard", "Letter Head")

		self.assertEqual(pdf, b"%PDF-1.7")
		get_print.assert_called_once_with(
			"Sales Invoice", "SINV-0001", "Standard", letterhead="Letter Head", as_pdf=True
		)
		get_pdf.assert_not_called()


EINVOICE_MODULE = "eu_einvoice.european_e_invoice.einvoice"
SALES_INVOICE_MODULE = "eu_einvoice.european_e_invoice.custom.sales_invoice"


class TestAttachEInvoiceXML(IntegrationTestCase):
	def test_passes_the_doctype_to_eu_einvoice(self):
		einvoice = MagicMock()
		einvoice.attach_xml_to_pdf.return_value = b"%PDF with XML"
		with patch.dict(sys.modules, {EINVOICE_MODULE: einvoice}):
			pdf = attach_einvoice_xml("Purchase Invoice", "PINV-0001", b"%PDF")

		self.assertEqual(pdf, b"%PDF with XML")
		einvoice.attach_xml_to_pdf.assert_called_once_with("PINV-0001", b"%PDF", doctype="Purchase Invoice")

	def test_older_eu_einvoice_only_supports_sales_invoice(self):
		# Older eu_einvoice releases have no generic `einvoice` module.
		sales_invoice = MagicMock()
		sales_invoice.attach_xml_to_pdf.return_value = b"%PDF with XML"
		with patch.dict(sys.modules, {EINVOICE_MODULE: None, SALES_INVOICE_MODULE: sales_invoice}):
			purchase_pdf = attach_einvoice_xml("Purchase Invoice", "PINV-0001", b"%PDF")
			sales_pdf = attach_einvoice_xml("Sales Invoice", "SINV-0001", b"%PDF")

		self.assertEqual(purchase_pdf, b"%PDF")
		self.assertEqual(sales_pdf, b"%PDF with XML")
		sales_invoice.attach_xml_to_pdf.assert_called_once_with("SINV-0001", b"%PDF")

	def test_broken_eu_einvoice_import_is_raised(self):
		# The generic module exists, but one of its own imports fails.
		def raise_missing_dependency(attr):
			raise ModuleNotFoundError("No module named 'drafthorse'", name="drafthorse")

		broken_einvoice = ModuleType(EINVOICE_MODULE)
		broken_einvoice.__getattr__ = raise_missing_dependency
		with patch.dict(sys.modules, {EINVOICE_MODULE: broken_einvoice}):
			with self.assertRaises(ModuleNotFoundError):
				attach_einvoice_xml("Purchase Invoice", "PINV-0001", b"%PDF")
