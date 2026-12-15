import frappe

from ednix_transport.accounting.price_list import default_selling_price_list
from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting
from ednix_transport.tests.utils import TransportTestCase

TEST_PRICE_LIST = "EDX Test Tickets"


class TestTicketInvoicePriceList(TransportTestCase):
	"""Ticket invoices take their Price List from Transport Accounting Settings, so they
	work on sites where ERPNext has no default selling price list anywhere."""

	def setUp(self):
		super().setUp()
		self._saved_selling = frappe.db.get_single_value("Selling Settings", "selling_price_list")
		self._saved_global = frappe.db.get_default("selling_price_list")
		self._saved_groups = dict(
			frappe.get_all("Customer Group", fields=["name", "default_price_list"], as_list=True)
		)
		self._saved_setting = frappe.db.get_value(
			"Transport Accounting Settings", self.company, "selling_price_list"
		)
		# Created first: ERPNext makes a new selling price list the Selling Settings default.
		if not frappe.db.exists("Price List", TEST_PRICE_LIST):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": TEST_PRICE_LIST,
					"currency": self.currency,
					"selling": 1,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)
		# Like a fresh site: no default price list on Selling Settings, in the global
		# defaults (they fill new documents), on customer groups or on the customer.
		frappe.db.set_single_value("Selling Settings", "selling_price_list", None)
		frappe.db.set_default("selling_price_list", None)
		frappe.db.sql("UPDATE `tabCustomer Group` SET default_price_list = NULL")
		frappe.db.sql("UPDATE `tabCustomer` SET default_price_list = NULL WHERE name LIKE %s", ("%Mbarga%",))
		frappe.clear_cache()

	def tearDown(self):
		frappe.db.set_single_value("Selling Settings", "selling_price_list", self._saved_selling)
		frappe.db.set_default("selling_price_list", self._saved_global)
		for group, price_list in self._saved_groups.items():
			frappe.db.set_value("Customer Group", group, "default_price_list", price_list)
		frappe.db.set_value(
			"Transport Accounting Settings", self.company, "selling_price_list", self._saved_setting
		)
		# Booking code commits, so the changes made in setUp are already committed: commit the
		# restore too, or the end-of-class rollback would leave the site without its defaults.
		frappe.db.commit()
		frappe.clear_cache()
		super().tearDown()

	def test_invoice_uses_the_transport_settings_price_list(self):
		settings = frappe.get_doc("Transport Accounting Settings", self.company)
		settings.selling_price_list = TEST_PRICE_LIST
		settings.save(ignore_permissions=True)

		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A",))
		tx = self._pay(booking)
		confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)

		invoice = frappe.get_doc(
			"Sales Invoice", {"custom_transport_booking": booking.name, "is_return": 0, "docstatus": 1}
		)
		self.assertEqual(invoice.selling_price_list, TEST_PRICE_LIST)
		self.assertEqual(invoice.price_list_currency, self.currency)
		self.assertEqual(invoice.plc_conversion_rate, 1)
		self.assertEqual(invoice.ignore_pricing_rule, 1)
		self.assertEqual(invoice.grand_total, booking.grand_total)

	def test_settings_refuse_a_price_list_that_cannot_be_used(self):
		other = "USD" if self.currency != "USD" else "EUR"
		name = f"EDX Test {other}"
		if not frappe.db.exists("Price List", name):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": name,
					"currency": other,
					"selling": 1,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)
		settings = frappe.get_doc("Transport Accounting Settings", self.company)
		settings.selling_price_list = name
		with self.assertRaises(frappe.ValidationError):
			settings.save(ignore_permissions=True)

		buying = "EDX Test Buying"
		if not frappe.db.exists("Price List", buying):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": buying,
					"currency": self.currency,
					"buying": 1,
					"selling": 0,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)
		settings.selling_price_list = buying
		with self.assertRaises(frappe.ValidationError):
			settings.save(ignore_permissions=True)

	def test_migrate_fills_an_empty_setting(self):
		from ednix_transport.accounting.price_list import setup_ticket_price_lists

		frappe.db.set_value("Transport Accounting Settings", self.company, "selling_price_list", None)
		setup_ticket_price_lists()
		filled = frappe.db.get_value("Transport Accounting Settings", self.company, "selling_price_list")
		self.assertTrue(filled)
		self.assertEqual(filled, default_selling_price_list(self.company))
		self.assertEqual(frappe.db.get_value("Price List", filled, "currency"), self.currency)
