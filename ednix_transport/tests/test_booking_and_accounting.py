import frappe
from frappe.utils import add_to_date, flt, now_datetime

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
from ednix_transport.tests.utils import TransportTestCase
from ednix_transport.ticketing.ticket_generator import build_qr_payload, verify_ticket_qr


class TestBookingAndAccounting(TransportTestCase):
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
				{
					"identification_type": "National ID (CNI)",
					"identification_number": "112233445",
					"full_name": "Alice Mbarga",
					"telephone": "+237690000001",
					"seat_number": "1A",
				},
				{
					"identification_type": "National ID (CNI)",
					"identification_number": "112233445",
					"full_name": "Paul Ndongo",
					"telephone": "+237690000002",
					"seat_number": "1b",
				},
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
		# One Sales Invoice per ticket, each linked both ways to its ticket.
		self.assertEqual(len(res["sales_invoices"]), 2)
		for si_name in res["sales_invoices"]:
			ticket = frappe.db.get_value("Sales Invoice", si_name, "custom_transport_ticket")
			self.assertIn(ticket, res["tickets"])
			self.assertEqual(frappe.db.get_value("Transport Ticket", ticket, "sales_invoice"), si_name)

		# Idempotent on a repeated provider callback.
		res_repeat = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		self.assertEqual(res_repeat["payment_entry"], res["payment_entry"])
		self.assertEqual(res_repeat["sales_invoices"], res["sales_invoices"])
		self.assertEqual(sorted(res_repeat["tickets"]), sorted(res["tickets"]))

		for si_name in res["sales_invoices"]:
			debit, credit = self._gl_totals(si_name)
			self.assertEqual(debit, 8000.0)
			self.assertEqual(credit, 8000.0)
			self.assertEqual(self._gl_totals(si_name, self.revenue_account)[1], 8000.0)
			self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si_name, "outstanding_amount")), 0.0)
		# One Payment Entry settles all the booking's invoices.
		pe = frappe.get_doc("Payment Entry", res["payment_entry"])
		self.assertEqual(sorted(r.reference_name for r in pe.references), sorted(res["sales_invoices"]))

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
		self.assertEqual(len(summary["sales_invoices"]), 2)
		self.assertEqual(len(summary["tickets"]), 2)
		self.assertEqual(frappe.db.get_value("Transport Booking", booking.name, "payment_status"), "Paid")

	def test_hold_token_cannot_create_two_bookings(self):
		sched = self._create_schedule()
		hold, _booking = self._book(sched, seats=("1C",))
		with self.assertRaises(SeatUnavailableError):
			create_booking_from_holds(
				schedule=sched.name,
				hold_token=hold["hold_token"],
				passengers=[
					{
						"identification_type": "National ID (CNI)",
						"identification_number": "112233445",
						"full_name": "Dup",
						"seat_number": "1C",
					}
				],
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
		invoices = [frappe.get_doc("Sales Invoice", n) for n in res["sales_invoices"]]
		self.assertAlmostEqual(
			sum(flt(si.grand_total) for si in invoices), flt(booking.grand_total), places=2
		)
		self.assertAlmostEqual(
			sum(flt(si.total_taxes_and_charges) for si in invoices), flt(booking.tax_amount), places=2
		)
		for si in invoices:
			self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(res["payment_status"], "Paid")

	def test_tickets_are_sold_without_vat_by_default(self):
		self._set_settings(charge_vat_on_tickets=0)
		sched = self._create_schedule(fare=8000, tax_template=self.tax_template)
		_hold, booking = self._book(sched, seats=("1A", "1B"), phone="+237690000013")
		self.assertEqual(flt(booking.grand_total), 16000.0)
		self.assertEqual(flt(booking.tax_amount), 0.0)
		self.assertFalse(booking.taxes_and_charges)

		tx = self._pay(booking)
		res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		for si_name in res["sales_invoices"]:
			si = frappe.get_doc("Sales Invoice", si_name)
			self.assertEqual(flt(si.grand_total), 8000.0)
			self.assertEqual(flt(si.total_taxes_and_charges), 0.0)
			self.assertEqual(si.taxes, [])
			self.assertEqual(self._gl_totals(si_name, self.vat_account), (0.0, 0.0))

	def test_underpayment_is_rejected(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1D",), phone="+237690000004")
		tx = self._pay(booking, amount=1000)
		with self.assertRaises(frappe.ValidationError):
			confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)

	def test_per_ticket_invoices_and_trip_completion_revenue(self):
		self._set_settings(revenue_recognition_method="On Trip Completion")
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
			self._set_settings(revenue_recognition_method="At Confirmed Sale")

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
