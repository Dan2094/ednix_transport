import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_to_date, flt, now_datetime

from ednix_transport.booking.reservation_engine import (
	confirm_booking_and_post_accounting,
	create_booking_from_holds,
	expire_unpaid_bookings,
)
from ednix_transport.booking.seat_locking import (
	SeatUnavailableError,
	create_seat_holds,
	release_expired_holds,
	release_seat_holds_by_token,
)
from ednix_transport.setup.install import after_install
from ednix_transport.ticketing.ticket_generator import build_qr_payload, verify_ticket_qr

BUS = "EDX-TEST-BUS"
DRIVER = "EDX-TEST-DRV"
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


class TestBookingAndAccounting(FrappeTestCase):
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
		tas.revenue_recognition_method = "At Confirmed Sale"
		tas.invoice_mode = "Per Booking"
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
		self._set_settings(revenue_recognition_method="At Confirmed Sale", invoice_mode="Per Booking")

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
			passengers=[{"full_name": f"Passenger {s}", "telephone": phone, "seat_number": s} for s in seats],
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

	# -------------------------------------------------------------------- tests

	def test_seat_hold_exclusivity_and_full_erpnext_accounting_flow(self):
		sched = self._create_schedule()
		self.assertEqual(sched.available_seats, 4)

		hold_a = create_seat_holds(sched.name, ["1A", "1B"], session_id="sess-a")
		self.assertEqual(len(hold_a["seats"]), 2)

		with self.assertRaises(SeatUnavailableError):
			create_seat_holds(sched.name, ["1A"], session_id="sess-b")

		booking = create_booking_from_holds(
			schedule=sched.name,
			hold_token=hold_a["hold_token"],
			passengers=[
				{"full_name": "Alice Mbarga", "telephone": "+237690000001", "seat_number": "1A"},
				{"full_name": "Paul Ndongo", "telephone": "+237690000002", "seat_number": "1b"},
			],
			customer_name="Alice Mbarga",
			customer_phone="+237690000001",
		)
		self.assertEqual(flt(booking.grand_total), 16000.0)

		tx = self._pay(booking)
		res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		self.assertEqual(res["booking_status"], "Confirmed")
		self.assertEqual(res["payment_status"], "Paid")
		self.assertEqual(len(res["tickets"]), 2)
		self.assertEqual(len(res["sales_invoices"]), 1)

		# Idempotent on a repeated provider callback.
		res_repeat = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		self.assertEqual(res_repeat["payment_entry"], res["payment_entry"])
		self.assertEqual(res_repeat["sales_invoices"], res["sales_invoices"])
		self.assertEqual(sorted(res_repeat["tickets"]), sorted(res["tickets"]))

		si_name = res["sales_invoices"][0]
		debit, credit = self._gl_totals(si_name)
		self.assertEqual(debit, 16000.0)
		self.assertEqual(credit, 16000.0)
		self.assertEqual(self._gl_totals(si_name, self.revenue_account)[1], 16000.0)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si_name, "outstanding_amount")), 0.0)

		sched.reload()
		self.assertEqual(sched.available_seats, 2)
		sold = frappe.get_all(
			"Schedule Seat Inventory", filters={"schedule": sched.name, "status": "Sold"}, pluck="booking"
		)
		self.assertEqual(sold, [booking.name, booking.name])

	def test_concurrent_holds_on_same_seat_have_one_winner(self):
		from ednix_transport.tests.concurrency import run_hold_race

		sched = self._create_schedule()
		frappe.db.commit()
		summary = run_hold_race(sched.name, seats=("1A", "1B"), workers=8)
		self.assertEqual(summary["errors"], [])
		self.assertEqual(summary["won"], 1)
		self.assertEqual(summary["lost"], 7)
		self.assertEqual(summary["active_holds_per_seat"], {"1A": 1, "1B": 1})
		sched.reload()
		self.assertEqual(sched.available_seats, 2)

	def test_concurrent_duplicate_payment_callbacks_post_once(self):
		from ednix_transport.tests.concurrency import run_confirm_race

		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1C", "1D"), phone="+237690000010")
		tx = self._pay(booking)
		frappe.db.commit()
		summary = run_confirm_race(booking.name, tx.name, workers=4)
		self.assertEqual([r[0] for r in summary["results"]], ["ok"] * 4)
		self.assertEqual(len(summary["payment_entries"]), 1)
		self.assertEqual(len(summary["sales_invoices"]), 1)
		self.assertEqual(len(summary["tickets"]), 2)
		self.assertEqual(frappe.db.get_value("Transport Booking", booking.name, "payment_status"), "Paid")

	def test_hold_token_cannot_create_two_bookings(self):
		sched = self._create_schedule()
		hold, _booking = self._book(sched, seats=("1C",))
		with self.assertRaises(SeatUnavailableError):
			create_booking_from_holds(
				schedule=sched.name,
				hold_token=hold["hold_token"],
				passengers=[{"full_name": "Dup", "seat_number": "1C"}],
				customer_name="Dup",
				customer_phone="+237690000009",
			)

	def test_release_and_expired_hold_reclaim(self):
		sched = self._create_schedule()
		hold = create_seat_holds(sched.name, ["1A"])
		self.assertEqual(release_seat_holds_by_token(sched.name, hold["hold_token"]), 1)
		self.assertEqual(
			frappe.db.get_value(
				"Schedule Seat Inventory", {"schedule": sched.name, "seat_number": "1A"}, "status"
			),
			"Available",
		)

		hold = create_seat_holds(sched.name, ["1A"])
		frappe.db.set_value(
			"Seat Hold", hold["seats"][0]["hold_id"], "expires_at", add_to_date(now_datetime(), minutes=-1)
		)
		# Another customer can take an expired hold before the scheduler runs ...
		hold_b = create_seat_holds(sched.name, ["1A"])
		self.assertEqual(frappe.db.get_value("Seat Hold", hold["seats"][0]["hold_id"], "status"), "Expired")
		# ... and the scheduler releases what is left.
		frappe.db.set_value(
			"Seat Hold", hold_b["seats"][0]["hold_id"], "expires_at", add_to_date(now_datetime(), minutes=-1)
		)
		self.assertGreaterEqual(release_expired_holds(), 1)
		sched.reload()
		self.assertEqual(sched.available_seats, 4)

	def test_tax_inclusive_fare_reconciles_with_invoice(self):
		sched = self._create_schedule(fare=9000, tax_template=self.tax_template, price_includes_tax=1)
		_hold, booking = self._book(sched, seats=("1A", "1B"), phone="+237690000003")
		self.assertAlmostEqual(flt(booking.grand_total), 18000.0, places=2)
		self.assertEqual(booking.taxes_and_charges, self.tax_template)

		tx = self._pay(booking)
		res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		si = frappe.get_doc("Sales Invoice", res["sales_invoices"][0])
		self.assertAlmostEqual(flt(si.grand_total), flt(booking.grand_total), places=2)
		self.assertAlmostEqual(flt(si.total_taxes_and_charges), flt(booking.tax_amount), places=2)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(res["payment_status"], "Paid")

	def test_underpayment_is_rejected(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1D",), phone="+237690000004")
		tx = self._pay(booking, amount=1000)
		with self.assertRaises(frappe.ValidationError):
			confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)

	def test_per_ticket_invoices_and_trip_completion_revenue(self):
		self._set_settings(revenue_recognition_method="On Trip Completion", invoice_mode="Per Ticket")
		try:
			sched = self._create_schedule()
			_hold, booking = self._book(sched, seats=("1A", "1B"), phone="+237690000005")
			tx = self._pay(booking)
			res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
			self.assertEqual(len(res["sales_invoices"]), 2)
			for si_name in res["sales_invoices"]:
				self.assertEqual(self._gl_totals(si_name, self.deferred_account)[1], 8000.0)
				self.assertEqual(self._gl_totals(si_name, self.revenue_account)[1], 0.0)

			sched.reload()
			sched.status = "Completed"
			sched.save(ignore_permissions=True)
			sched.reload()
			self.assertTrue(sched.revenue_recognition_entry)
			je = sched.revenue_recognition_entry
			self.assertEqual(self._gl_totals(je, self.deferred_account)[0], 16000.0)
			self.assertEqual(self._gl_totals(je, self.revenue_account)[1], 16000.0)
			for t in res["tickets"]:
				self.assertEqual(frappe.db.get_value("Transport Ticket", t, "revenue_journal_entry"), je)
		finally:
			self._set_settings(revenue_recognition_method="At Confirmed Sale", invoice_mode="Per Booking")

	def test_payment_entry_cancel_reverts_booking_payment(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1C",), phone="+237690000006")
		tx = self._pay(booking)
		res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		frappe.get_doc("Payment Entry", res["payment_entry"]).cancel()
		booking.reload()
		self.assertEqual(booking.payment_status, "Unpaid")
		self.assertEqual(flt(booking.outstanding_amount), flt(booking.grand_total))
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", tx.name, "payment_status"), "Reversed"
		)

	def test_unpaid_booking_expiry_frees_seats(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A",), phone="+237690000007")
		frappe.db.set_value(
			"Transport Booking", booking.name, "payment_deadline", add_to_date(now_datetime(), minutes=-1)
		)
		expire_unpaid_bookings()
		self.assertEqual(frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Expired")
		self.assertEqual(
			frappe.db.get_value(
				"Schedule Seat Inventory", {"schedule": sched.name, "seat_number": "1A"}, "status"
			),
			"Available",
		)

	def test_ticket_qr_verification(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1B",), phone="+237690000008")
		res = confirm_booking_and_post_accounting(
			booking.name, payment_transaction_name=self._pay(booking).name
		)
		ticket = res["tickets"][0]
		with self.assertRaises(frappe.ValidationError):
			verify_ticket_qr(build_qr_payload(ticket, "forged-token"))
		self.assertTrue(frappe.db.get_value("Transport Ticket", ticket, "qr_code"))
