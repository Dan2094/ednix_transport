import zlib

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_to_date, flt, now_datetime

from ednix_transport.accounting.price_list import default_selling_price_list
from ednix_transport.booking.reservation_engine import create_booking_from_holds
from ednix_transport.booking.seat_locking import create_seat_holds
from ednix_transport.setup.install import after_install

BUS = "EDX-TEST-BUS"
DRIVER = "EDX-TEST-DRV"
HOSTESS = "EDX-TEST-HST"
ROUTE = "EDX-YDE-DLA"
BRANCH = "EDX-BR-YDE"
SEAT_CONFIG = "EDX-TEST-2X2"
TAX_TEMPLATE_TITLE = "EDX Test TVA 19.25"


def _get_or_create_account(company, account_name, root_type, account_type=None):
	abbr = frappe.get_cached_value("Company", company, "abbr")
	name = f"{account_name} - {abbr}"
	if frappe.db.exists("Account", name):
		return name
	parent = frappe.db.get_value(
		"Account", {"company": company, "is_group": 1, "root_type": root_type}, "name", order_by="lft desc"
	)
	acc = frappe.new_doc("Account")
	acc.account_name = account_name
	acc.company = company
	acc.parent_account = parent
	acc.root_type = root_type
	acc.account_type = account_type
	acc.insert(ignore_permissions=True)
	return acc.name


class TransportTestCase(FrappeTestCase):
	"""Shared master data and helpers for the Ednix Transport test suites."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		after_install()
		cls.company = (
			frappe.defaults.get_global_default("company") or frappe.get_all("Company", pluck="name")[0]
		)
		cls.currency = frappe.get_cached_value("Company", cls.company, "default_currency")
		cls._ensure_accounting_settings()
		cls._ensure_master_data()
		frappe.db.commit()

	@classmethod
	def _ensure_accounting_settings(cls):
		c = cls.company
		cls.deferred_account = _get_or_create_account(c, "EDX Deferred Transport Revenue", "Liability")
		cls.revenue_account = _get_or_create_account(c, "EDX Transport Revenue", "Income")
		cls.clearing_account = _get_or_create_account(c, "EDX Mobile Money Clearing", "Asset", "Bank")
		cls.bank_account = _get_or_create_account(c, "EDX Settlement Bank", "Asset", "Bank")
		cls.cash_account = _get_or_create_account(c, "EDX Agency Cash", "Asset", "Cash")
		cls.vat_account = _get_or_create_account(c, "EDX TVA Collectee", "Liability", "Tax")
		cls.cost_center = frappe.get_cached_value("Company", c, "cost_center")

		tax_name = frappe.db.get_value(
			"Sales Taxes and Charges Template", {"title": TAX_TEMPLATE_TITLE, "company": c}
		)
		if not tax_name:
			tpl = frappe.new_doc("Sales Taxes and Charges Template")
			tpl.title = TAX_TEMPLATE_TITLE
			tpl.company = c
			tpl.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": cls.vat_account,
					"description": "TVA 19.25%",
					"rate": 19.25,
					"cost_center": cls.cost_center,
				},
			)
			tpl.insert(ignore_permissions=True)
			tax_name = tpl.name
		cls.tax_template = tax_name

		receivable = frappe.get_cached_value("Company", c, "default_receivable_account")
		tas = (
			frappe.get_doc("Transport Accounting Settings", c)
			if frappe.db.exists("Transport Accounting Settings", c)
			else frappe.new_doc("Transport Accounting Settings")
		)
		tas.company = c
		tas.default_ticket_item = "BUS-TICKET"
		tas.default_cost_center = cls.cost_center
		tas.default_tax_template = None
		# Most tests check the VAT arithmetic; tickets are sold without VAT by default.
		tas.charge_vat_on_tickets = 1
		tas.selling_price_list = default_selling_price_list(c, create=True)
		tas.revenue_recognition_method = "At Confirmed Sale"
		tas.invoice_mode = "Per Ticket"
		tas.receivable_account = receivable
		tas.customer_advance_account = cls.deferred_account
		tas.transport_revenue_account = cls.revenue_account
		tas.vat_account = cls.vat_account
		tas.mobile_money_clearing_account = cls.clearing_account
		tas.bank_account = cls.bank_account
		tas.cash_account = cls.cash_account
		tas.save(ignore_permissions=True)

	@classmethod
	def _ensure_master_data(cls):
		c = cls.company
		if not frappe.db.exists("Transport Company", {"company": c}):
			tc = frappe.new_doc("Transport Company")
			tc.company = c
			tc.company_name = "Ednix Express"
			tc.legal_name = "Ednix Express SARL"
			tc.phone = "+237600000000"
			tc.default_currency = cls.currency
			tc.default_language = "fr"
			tc.insert(ignore_permissions=True)
		cls.tc_name = frappe.db.get_value("Transport Company", {"company": c}, "name")

		for code, name, city in [
			("EDX-TERM-YDE", "Mvan Terminal", "Yaounde"),
			("EDX-TERM-DLA", "Bonaberi Terminal", "Douala"),
		]:
			if not frappe.db.exists("Bus Terminal", code):
				frappe.get_doc(
					{"doctype": "Bus Terminal", "terminal_code": code, "terminal_name": name, "city": city}
				).insert(ignore_permissions=True)

		if not frappe.db.exists("Transport Branch", BRANCH):
			frappe.get_doc(
				{
					"doctype": "Transport Branch",
					"branch_code": BRANCH,
					"branch_name": "Yaounde Central Agency",
					"company": c,
					"transport_company": cls.tc_name,
					"terminal": "EDX-TERM-YDE",
					"cost_center": cls.cost_center,
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Travel Class", "VIP"):
			frappe.get_doc({"doctype": "Travel Class", "class_name": "VIP"}).insert(ignore_permissions=True)
		frappe.db.set_value("Travel Class", "VIP", "is_vip", 1)
		make_hostess(HOSTESS, "Grace Ewane")

		if not frappe.db.exists("Transport Route", ROUTE):
			frappe.get_doc(
				{
					"doctype": "Transport Route",
					"route_code": ROUTE,
					"route_name": "Yaounde - Douala",
					"company": c,
					"origin_terminal": "EDX-TERM-YDE",
					"destination_terminal": "EDX-TERM-DLA",
					"estimated_duration_minutes": 240,
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Bus Type", "EDX VIP Coach"):
			frappe.get_doc(
				{
					"doctype": "Bus Type",
					"type_name": "EDX VIP Coach",
					"default_capacity": 4,
					"travel_class": "VIP",
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Bus Seat Configuration", SEAT_CONFIG):
			cfg = frappe.new_doc("Bus Seat Configuration")
			cfg.configuration_name = SEAT_CONFIG
			cfg.bus_type = "EDX VIP Coach"
			cfg.grid_rows = 1
			cfg.grid_columns = 4
			for idx, snum in enumerate(["1A", "1B", "1C", "1D"], start=1):
				cfg.append(
					"seats",
					{
						"seat_number": snum,
						"seat_row": 1,
						"seat_column": idx,
						"seat_class": "VIP",
						"is_available_for_sale": 1,
					},
				)
			cfg.insert(ignore_permissions=True)

		if not frappe.db.exists("Transport Bus", BUS):
			frappe.get_doc(
				{
					"doctype": "Transport Bus",
					"bus_code": BUS,
					"registration_number": "LT-100-EDX",
					"company": c,
					"bus_type": "EDX VIP Coach",
					"seat_configuration": SEAT_CONFIG,
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Transport Driver", DRIVER):
			frappe.get_doc(
				{
					"doctype": "Transport Driver",
					"driver_code": DRIVER,
					"full_name": "Jean Kamga",
					"driving_license_number": "CM-D-99881",
					"license_expiry": add_days(now_datetime().date(), 365),
					"telephone": "+237600000001",
				}
			).insert(ignore_permissions=True)

	# ------------------------------------------------------------------ helpers

	def setUp(self):
		# Earlier runs commit their data; retire their schedules so bus/driver overlap checks pass.
		frappe.db.sql(
			"UPDATE `tabTransport Schedule` SET status = 'Cancelled' WHERE bus = %s AND status NOT IN ('Cancelled', 'Completed')",
			(BUS,),
		)
		self._set_settings(revenue_recognition_method="At Confirmed Sale", charge_vat_on_tickets=1)

	def _set_settings(self, **values):
		frappe.db.set_value("Transport Accounting Settings", self.company, values)

	def _create_schedule(self, fare=8000, tax_template=None, price_includes_tax=0):
		sched = frappe.new_doc("Transport Schedule")
		sched.company = self.company
		sched.transport_company = self.tc_name
		sched.branch = BRANCH
		sched.route = ROUTE
		sched.bus = BUS
		sched.driver = DRIVER
		sched.travel_class = "VIP"
		sched.hostess = HOSTESS
		sched.departure_datetime = add_days(now_datetime(), 2)
		sched.estimated_arrival_datetime = add_to_date(sched.departure_datetime, hours=4)
		sched.append(
			"fares",
			{
				"travel_class": "VIP",
				"fare": fare,
				"currency": self.currency,
				"tax_template": tax_template,
				"price_includes_tax": price_includes_tax,
			},
		)
		sched.insert(ignore_permissions=True)
		return sched

	def _book(self, sched, seats=("1A", "1B"), phone="+237690000001"):
		hold = create_seat_holds(sched.name, list(seats), session_id="sess")
		booking = create_booking_from_holds(
			schedule=sched.name,
			hold_token=hold["hold_token"],
			passengers=[
				{
					"identification_type": "National ID (CNI)",
					"identification_number": "112233445",
					"full_name": f"Passenger {s}",
					"telephone": phone,
					"seat_number": s,
				}
				for s in seats
			],
			customer_name="Alice Mbarga",
			customer_phone=phone,
		)
		return hold, booking

	def _pay(self, booking, amount=None):
		tx = frappe.new_doc("Transport Payment Transaction")
		tx.company = self.company
		tx.booking = booking.name
		tx.customer = booking.customer
		tx.transaction_reference = f"TX-{booking.name}-{frappe.generate_hash(length=6)}"
		tx.provider_transaction_id = f"MTN-{frappe.generate_hash(length=10)}"
		tx.idempotency_key = frappe.generate_hash(length=16)
		tx.payment_method = "MTN Mobile Money"
		tx.amount = booking.grand_total if amount is None else amount
		tx.currency = booking.currency
		tx.initiated_at = now_datetime()
		tx.verified_at = now_datetime()
		tx.payment_status = "Successful"
		tx.insert(ignore_permissions=True)
		return tx

	def _gl_totals(self, voucher_no, account=None):
		filters = {"voucher_no": voucher_no, "is_cancelled": 0}
		if account:
			filters["account"] = account
		rows = frappe.get_all("GL Entry", filters=filters, fields=["debit", "credit"])
		return sum(flt(r.debit) for r in rows), sum(flt(r.credit) for r in rows)


def hostess_id_number(code: str) -> str:
	"""A 9-digit CNI number, fixed for each test hostess."""
	return f"{zlib.crc32(code.encode()) % 10**9:09d}"


def make_hostess(code: str, full_name: str) -> str:
	if frappe.db.exists("Transport Hostess", code):
		frappe.db.set_value(
			"Transport Hostess",
			code,
			{"identification_type": "National ID (CNI)", "identification_number": hostess_id_number(code)},
		)
	else:
		frappe.get_doc(
			{
				"doctype": "Transport Hostess",
				"hostess_code": code,
				"full_name": full_name,
				"telephone": "+237600000009",
				"identification_type": "National ID (CNI)",
				"identification_number": hostess_id_number(code),
			}
		).insert(ignore_permissions=True)
	return code
