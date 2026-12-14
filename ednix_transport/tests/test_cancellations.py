import frappe
from frappe.utils import add_to_date, flt, now_datetime

from ednix_transport.accounting.revenue_recognition import recognize_revenue_for_schedule
from ednix_transport.api.cancellations import get_cancellation_quote as api_quote
from ednix_transport.booking.cancellation import (
	CancellationNotAllowed,
	cancel_booking,
	cancel_schedule,
	get_cancellation_quote,
	mark_refund_paid,
)
from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting
from ednix_transport.booking.seat_locking import create_seat_holds
from ednix_transport.tests.utils import TransportTestCase

POLICY = [(48, 90), (24, 75), (2, 50)]


class TestCancellations(TransportTestCase):
	def setUp(self):
		super().setUp()
		settings = frappe.get_single("Transport Settings")
		settings.allow_customer_cancellation = 1
		settings.cancellation_cutoff_hours = 2
		settings.set("cancellation_policy", [])
		for hours, percent in POLICY:
			settings.append(
				"cancellation_policy", {"hours_before_departure": hours, "refund_percent": percent}
			)
		settings.save(ignore_permissions=True)
		frappe.db.commit()

	# ------------------------------------------------------------------ helpers

	def _confirmed(self, seats=("1A", "1B"), hours_to_departure=72, tax=True, paid=True):
		sched = self._create_schedule(tax_template=self.tax_template if tax else None)
		_hold, booking = self._book(sched, seats=seats)
		if paid:
			tx = self._pay(booking)
			res = confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		else:
			tx = None
			res = confirm_booking_and_post_accounting(booking.name, allow_unpaid_credit=True)
		self._move_departure(sched, hours_to_departure)
		return sched, frappe.get_doc("Transport Booking", booking.name), tx, res

	def _move_departure(self, sched, hours):
		departure = add_to_date(now_datetime(), hours=hours)
		sched.db_set(
			{"departure_datetime": departure, "estimated_arrival_datetime": add_to_date(departure, hours=4)},
			update_modified=False,
		)
		frappe.db.commit()

	def _ticket(self, booking, seat):
		return frappe.db.get_value("Transport Ticket", {"booking": booking.name, "seat_number": seat}, "name")

	def _seat_status(self, sched, seat):
		return frappe.db.get_value(
			"Schedule Seat Inventory", {"schedule": sched.name, "seat_number": seat}, "status"
		)

	def _balance(self, account, vouchers):
		rows = frappe.get_all(
			"GL Entry",
			filters={"account": account, "voucher_no": ["in", vouchers], "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		return flt(sum(flt(r.debit) - flt(r.credit) for r in rows), 2)

	def _booking_vouchers(self, booking):
		vouchers = frappe.get_all(
			"Sales Invoice", {"custom_transport_booking": booking.name, "docstatus": 1}, pluck="name"
		)
		vouchers += frappe.get_all(
			"Payment Entry", {"custom_transport_booking": booking.name, "docstatus": 1}, pluck="name"
		)
		return vouchers

	# ------------------------------------------------------------------ pending bookings

	def test_cancel_pending_booking_releases_seats(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A", "1B"))
		self.assertEqual(self._seat_status(sched, "1A"), "Held")

		result = cancel_booking(booking.name, reason="Change of plans", cancelled_by="Customer")
		self.assertEqual(result["booking_status"], "Cancelled")
		self.assertIsNone(result["refund"])
		self.assertEqual(self._seat_status(sched, "1A"), "Available")
		self.assertEqual(frappe.db.get_value("Transport Schedule", sched.name, "available_seats"), 4)
		self.assertFalse(frappe.db.exists("Seat Hold", {"booking": booking.name, "status": "Active"}))
		# The seats can be booked again straight away.
		self.assertEqual(len(create_seat_holds(sched.name, ["1A", "1B"], session_id="other")["seats"]), 2)

	# ------------------------------------------------------------------ confirmed bookings

	def test_full_cancellation_with_full_refund_reverses_the_accounting(self):
		sched, booking, tx, res = self._confirmed(seats=("1A", "1B"))
		grand_total = flt(booking.grand_total)
		self.assertEqual(grand_total, 19080.0)  # 2 x (8000 + 19.25% TVA)

		result = cancel_booking(booking.name, reason="Sick", cancelled_by="Agent", refund_percent=100)
		self.assertEqual(result["booking_status"], "Cancelled")
		self.assertEqual(result["refund_percent"], 100)
		self.assertEqual(result["refund_amount"], grand_total)
		self.assertEqual(result["retained_amount"], 0)
		self.assertEqual(len(result["credit_notes"]), 1)
		for seat in ("1A", "1B"):
			self.assertEqual(self._seat_status(sched, seat), "Available")
			ticket = frappe.get_doc("Transport Ticket", self._ticket(booking, seat))
			self.assertEqual(ticket.ticket_status, "Cancelled")
			self.assertEqual(ticket.refund, result["refund"])

		refund = frappe.get_doc("Transport Refund", result["refund"])
		self.assertEqual(refund.status, "Pending")
		self.assertEqual(refund.payout_method, "MTN Mobile Money")
		self.assertEqual(refund.original_payment_transaction, tx.name)

		pe = mark_refund_paid(refund.name, "MTN Mobile Money", "MP-REFUND-001")
		self.assertEqual(frappe.db.get_value("Payment Entry", pe, "payment_type"), "Pay")
		self.assertEqual(mark_refund_paid(refund.name, "MTN Mobile Money", "MP-REFUND-001"), pe)  # idempotent

		booking.reload()
		self.assertEqual(booking.payment_status, "Refunded")
		self.assertEqual(flt(booking.paid_amount), 0)
		self.assertEqual(flt(booking.refunded_amount), grand_total)
		self.assertEqual(flt(booking.outstanding_amount), 0)
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", tx.name, "payment_status"), "Refunded"
		)

		vouchers = self._booking_vouchers(booking)
		receivable = frappe.get_cached_value("Company", self.company, "default_receivable_account")
		self.assertEqual(self._balance(receivable, vouchers), 0)
		self.assertEqual(self._balance(self.revenue_account, vouchers), 0)
		self.assertEqual(self._balance(self.vat_account, vouchers), 0)
		self.assertEqual(self._balance(self.clearing_account, vouchers), 0)

	def test_partial_cancellation_applies_policy_and_keeps_the_rest(self):
		sched, booking, _tx, _res = self._confirmed(seats=("1A", "1B"), hours_to_departure=30)
		ticket_a = self._ticket(booking, "1A")

		quote = get_cancellation_quote(booking.name, [ticket_a], cancelled_by="Customer")
		self.assertEqual(quote["refund_percent"], 75)
		self.assertEqual(quote["refund_amount"], 7155.0)  # 75% of 9540

		result = cancel_booking(booking.name, [ticket_a], cancelled_by="Customer")
		self.assertEqual(result["booking_status"], "Partially Cancelled")
		self.assertEqual(result["credited_amount"], 7155.0)
		self.assertEqual(result["refund_amount"], 7155.0)
		self.assertEqual(result["retained_amount"], 2385.0)
		self.assertEqual(self._seat_status(sched, "1A"), "Available")
		self.assertEqual(self._seat_status(sched, "1B"), "Sold")
		self.assertEqual(
			frappe.db.get_value("Transport Ticket", self._ticket(booking, "1B"), "ticket_status"), "Issued"
		)

		booking.reload()
		self.assertEqual(booking.payment_status, "Paid")
		self.assertEqual(flt(booking.cancelled_amount), 7155.0)
		self.assertEqual(flt(booking.outstanding_amount), 0)

		mark_refund_paid(result["refund"], "Orange Money", "OM-REF-9")
		booking.reload()
		self.assertEqual(booking.payment_status, "Partially Refunded")
		self.assertEqual(flt(booking.paid_amount), 19080.0 - 7155.0)

		vouchers = self._booking_vouchers(booking)
		# Revenue kept: the full second ticket plus 25% of the first one.
		self.assertEqual(self._balance(self.revenue_account, vouchers), -(8000 + 2000))

		# Cancelling the remaining ticket closes the booking.
		result2 = cancel_booking(booking.name, cancelled_by="Customer")
		self.assertEqual(result2["booking_status"], "Cancelled")
		self.assertEqual(result2["cancelled_tickets"], [self._ticket(booking, "1B")])

	def test_cancelling_the_same_ticket_twice_is_refused(self):
		_sched, booking, _tx, _res = self._confirmed(seats=("1A",))
		ticket = self._ticket(booking, "1A")
		cancel_booking(booking.name, [ticket], cancelled_by="Agent")
		with self.assertRaises(CancellationNotAllowed):
			cancel_booking(booking.name, [ticket], cancelled_by="Agent")
		self.assertEqual(frappe.db.count("Transport Refund", {"booking": booking.name}), 1)

	def test_cutoff_and_departure_rules(self):
		sched, booking, _tx, _res = self._confirmed(seats=("1A",), hours_to_departure=1)
		with self.assertRaises(CancellationNotAllowed):
			cancel_booking(booking.name, cancelled_by="Customer")

		# An agent can still cancel; under 2 hours the policy refunds nothing.
		result = cancel_booking(booking.name, cancelled_by="Agent", reason="No-show warning")
		self.assertEqual(result["refund_percent"], 0)
		self.assertEqual(result["credit_notes"], [])
		self.assertEqual(frappe.db.get_value("Transport Refund", result["refund"], "status"), "Not Required")
		self.assertEqual(self._seat_status(sched, "1A"), "Available")

		sched2, booking2, _tx2, _res2 = self._confirmed(seats=("1C",), hours_to_departure=-1)
		with self.assertRaises(CancellationNotAllowed):
			cancel_booking(booking2.name, cancelled_by="Agent")

	def test_on_trip_completion_retained_share_leaves_deferred_revenue(self):
		self._set_settings(revenue_recognition_method="On Trip Completion")
		sched, booking, _tx, _res = self._confirmed(seats=("1A", "1B"), hours_to_departure=10)
		result = cancel_booking(booking.name, [self._ticket(booking, "1A")], cancelled_by="Customer")
		self.assertEqual(result["refund_percent"], 50)
		refund = frappe.get_doc("Transport Refund", result["refund"])
		self.assertTrue(refund.retained_revenue_entry)
		self.assertEqual(self._gl_totals(refund.retained_revenue_entry, self.revenue_account)[1], 4000.0)

		recognition = recognize_revenue_for_schedule(sched.name)
		self.assertEqual(self._gl_totals(recognition, self.revenue_account)[1], 8000.0)

		vouchers = [*self._booking_vouchers(booking), refund.retained_revenue_entry, recognition]
		self.assertEqual(self._balance(self.deferred_account, vouchers), 0)
		self.assertEqual(self._balance(self.revenue_account, vouchers), -12000.0)

	def test_per_ticket_invoices_are_credited_individually(self):
		self._set_settings(invoice_mode="Per Ticket")
		_sched, booking, _tx, res = self._confirmed(seats=("1A", "1B"))
		self.assertEqual(len(res["sales_invoices"]), 2)
		ticket_b = self._ticket(booking, "1B")
		result = cancel_booking(booking.name, [ticket_b], cancelled_by="Agent", refund_percent=100)
		self.assertEqual(len(result["credit_notes"]), 1)
		cn = frappe.get_doc("Sales Invoice", result["credit_notes"][0])
		self.assertEqual(
			cn.return_against, frappe.db.get_value("Transport Ticket", ticket_b, "sales_invoice")
		)
		self.assertEqual(flt(cn.grand_total), -9540.0)

	def test_unpaid_credit_booking_is_credited_without_refund(self):
		_sched, booking, _tx, res = self._confirmed(seats=("1A",), paid=False)
		invoice = res["sales_invoices"][0]
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")), 9540.0)

		result = cancel_booking(booking.name, cancelled_by="Agent", refund_percent=100)
		self.assertEqual(result["refund_amount"], 0)
		self.assertEqual(frappe.db.get_value("Transport Refund", result["refund"], "status"), "Not Required")
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")), 0)
		booking.reload()
		self.assertEqual(flt(booking.outstanding_amount), 0)

	def test_cancelling_refund_payment_reopens_refund(self):
		_sched, booking, _tx, _res = self._confirmed(seats=("1A",))
		result = cancel_booking(booking.name, cancelled_by="Agent", refund_percent=100)
		pe = frappe.get_doc("Payment Entry", mark_refund_paid(result["refund"], "Agency Cash", "RCPT-77"))
		pe.cancel()
		self.assertEqual(frappe.db.get_value("Transport Refund", result["refund"], "status"), "Pending")
		booking.reload()
		self.assertEqual(booking.payment_status, "Paid")
		self.assertEqual(flt(booking.refunded_amount), 0)

	# ------------------------------------------------------------------ trip cancellation

	def test_operator_trip_cancellation_refunds_everyone(self):
		sched, paid_booking, _tx, _res = self._confirmed(seats=("1A", "1B"), hours_to_departure=3)
		_hold, pending_booking = self._book(sched, seats=("1C",), phone="+237690000002")

		outcome = cancel_schedule(sched.name, reason="Bus breakdown")
		self.assertEqual(outcome["failed"], [])
		self.assertEqual(len(outcome["cancelled"]), 2)
		self.assertEqual(frappe.db.get_value("Transport Schedule", sched.name, "status"), "Cancelled")
		self.assertEqual(
			frappe.db.get_value("Transport Booking", pending_booking.name, "booking_status"), "Cancelled"
		)
		paid = next(o for o in outcome["cancelled"] if o["booking"] == paid_booking.name)
		self.assertEqual(paid["refund_percent"], 100)
		self.assertEqual(paid["refund_amount"], 19080.0)

		# Running it again is harmless.
		self.assertEqual(cancel_schedule(sched.name)["cancelled"], [])

	# ------------------------------------------------------------------ public API

	def test_public_quote_requires_matching_phone(self):
		_sched, booking, _tx, _res = self._confirmed(seats=("1A",))
		with self.assertRaises(frappe.DoesNotExistError):
			api_quote(booking.name, "+237699999999")
		quote = api_quote(booking.name, booking.customer_phone)["data"]
		self.assertEqual(quote["refund_percent"], 90)
