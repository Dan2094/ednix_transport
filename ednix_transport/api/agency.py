"""Counter operations for agency staff: taking payment for an online reservation."""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from ednix_transport.booking.fare_engine import get_currency_precision
from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting

COUNTER_METHODS = ("Agency Cash", "Bank Transfer", "Bank Card")
COUNTER_ROLES = (
	"System Manager",
	"Transport Administrator",
	"Transport Manager",
	"Booking Manager",
	"Booking Agent",
	"Ticketing Officer",
	"Transport Finance Manager",
	"Transport Accountant",
)


@frappe.whitelist(methods=["POST"])
def record_agency_payment(booking: str, payment_method: str = "Agency Cash", reference: str | None = None):
	"""Records a payment taken at the counter and confirms the booking (tickets, invoice, payment).

	For a customer who reserved online and pays at an agency. The full outstanding amount is
	taken; the money goes to the branch's cash account (or the bank account for transfers/cards).
	"""
	if not set(COUNTER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("You are not allowed to take payments."), frappe.PermissionError)
	frappe.has_permission("Transport Booking", "write", booking, throw=True)
	if payment_method not in COUNTER_METHODS:
		frappe.throw(_("Payment method must be one of: {0}.").format(", ".join(COUNTER_METHODS)))

	bk = frappe.get_doc("Transport Booking", booking)
	if bk.booking_status != "Pending Payment" or bk.payment_status == "Paid":
		frappe.throw(_("Booking {0} is not awaiting payment.").format(bk.name))
	precision = get_currency_precision(bk.currency)
	amount = flt(bk.outstanding_amount or bk.grand_total, precision)
	if amount <= 0:
		frappe.throw(_("Booking {0} has nothing left to pay.").format(bk.name))

	suffix = frappe.generate_hash(length=8).upper()
	tx = frappe.new_doc("Transport Payment Transaction")
	tx.company = bk.company
	tx.booking = bk.name
	tx.customer = bk.customer
	tx.transaction_reference = f"AGY-{bk.name}-{suffix}"
	tx.provider_transaction_id = (reference or "").strip() or f"COUNTER-{suffix}"
	tx.idempotency_key = f"counter-{bk.name}-{suffix}"
	tx.payment_method = payment_method
	tx.amount = amount
	tx.currency = bk.currency
	tx.initiated_at = now_datetime()
	tx.verified_at = now_datetime()
	tx.payment_status = "Successful"
	tx.insert(ignore_permissions=True)

	result = confirm_booking_and_post_accounting(bk.name, payment_transaction_name=tx.name)
	return {"transaction": tx.name, "amount": amount, "currency": bk.currency, "result": result}


@frappe.whitelist(methods=["POST"])
def book_return(booking: str, schedule: str, seat_numbers, tickets=None):
	"""Counter staff put a round trip's return on a trip (book an open return or change it).

	Seats must be free; the 12-hour rule applies as online.
	"""
	import json

	from ednix_transport.booking import round_trip

	if not set(COUNTER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("You are not allowed to change bookings."), frappe.PermissionError)
	frappe.has_permission("Transport Booking", "write", booking, throw=True)
	if isinstance(seat_numbers, str):
		seat_numbers = (
			json.loads(seat_numbers)
			if seat_numbers.strip().startswith("[")
			else [s.strip() for s in seat_numbers.split(",") if s.strip()]
		)
	if isinstance(tickets, str):
		tickets = json.loads(tickets) if tickets.strip() else None
	return round_trip.book_return(booking, schedule, seat_numbers, ticket_names=tickets or None, by="Agent")


@frappe.whitelist(methods=["GET"])
def return_status(booking: str):
	"""What the Book Return dialog needs: changeable return tickets and the allowed window."""
	from ednix_transport.booking import round_trip

	frappe.has_permission("Transport Booking", "read", booking, throw=True)
	bk = frappe.get_doc("Transport Booking", booking)
	outbound = frappe.get_doc("Transport Schedule", bk.schedule)
	return {
		"tickets": round_trip.changeable_return_tickets(bk.name),
		"from_city": bk.return_from_city,
		"to_city": bk.return_to_city,
		"earliest_departure": str(round_trip.earliest_return_departure(outbound)),
		"valid_until": str(bk.return_valid_until) if bk.return_valid_until else None,
		"cutoff_hours": round_trip.get_settings().cutoff_hours,
	}


@frappe.whitelist(methods=["GET"])
def return_trips(booking: str, date: str | None = None):
	"""Book Return dialog: trips the return can go on, one day at a time."""
	from ednix_transport.api.website import return_trips_for

	frappe.has_permission("Transport Booking", "read", booking, throw=True)
	return return_trips_for(frappe.get_doc("Transport Booking", booking), date)


@frappe.whitelist(methods=["GET"])
def return_seat_map(booking: str, schedule: str):
	"""Book Return dialog: the trip's seat map, with the seats the return tickets can take."""
	from ednix_transport.api.website import return_seat_map_for

	frappe.has_permission("Transport Booking", "read", booking, throw=True)
	return return_seat_map_for(frappe.get_doc("Transport Booking", booking), schedule)
