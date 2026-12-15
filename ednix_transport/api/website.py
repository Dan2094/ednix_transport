"""JSON endpoints used by the booking website's live views (guest, rate-limited)."""

import json

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from ednix_transport.api.payments import _get_booking_for_customer, _ok
from ednix_transport.api.public import _get_public_schedule, seat_map_data
from ednix_transport.booking import round_trip
from ednix_transport.website import data


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def search(from_city: str | None = None, to_city: str | None = None, date: str | None = None):
	return _ok(data.search_schedules(from_city, to_city, date))


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def cities():
	return _ok(data.list_cities())


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=30, seconds=60)
def booking_details(booking_reference: str, customer_phone: str):
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	return _ok(data.get_booking_details(booking))


# ---------------------------------------------------------------- round trips


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def return_trips(outbound: str, date: str | None = None):
	"""Return trips for a new round trip, priced as return legs (discount applied)."""
	_get_public_schedule(outbound)
	if not round_trip.get_settings().enabled:
		raise round_trip.ReturnNotAllowed(_("Round trips are not sold online at the moment."))
	return _ok(data.search_return_trips(outbound, date))


def _list(value) -> list | None:
	if value in (None, "", []):
		return None
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			value = value.split(",")
	if not isinstance(value, list):
		frappe.throw(_("Expected a list."))
	return [str(v).strip() for v in value if str(v).strip()] or None


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=60, seconds=60)
def my_return_trips(booking_reference: str, customer_phone: str, date: str | None = None):
	"""Trips the customer's return can be booked or changed to."""
	booking = frappe.get_doc(
		"Transport Booking", _get_booking_for_customer(booking_reference, customer_phone)
	)
	return _ok(return_trips_for(booking, date))


def return_trips_for(booking, date: str | None = None) -> dict:
	"""Trips a round trip's return can go on (one day), for the customer page and the desk."""
	if booking.journey_type != round_trip.ROUND_TRIP:
		raise round_trip.ReturnNotAllowed(_("Booking {0} is not a round trip.").format(booking.name))
	tickets = round_trip.changeable_return_tickets(booking.name)
	result = data.search_return_trips(
		booking.schedule,
		date,
		classes=[t.travel_class for t in tickets if t.travel_class],
		valid_until=booking.return_valid_until,
	)
	# The return is already paid: show what is included rather than a price.
	for trip in result["trips"]:
		trip["price_from"] = None
		for c in trip["classes"]:
			c["price"] = None
	for d in result["days"]:
		d["price_from"] = None
	result["tickets"] = [{"ticket": t.name, "passenger_name": t.passenger_name} for t in tickets]
	return result


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=120, seconds=60)
def my_return_seat_map(booking_reference: str, customer_phone: str, schedule: str):
	"""Seat map of a return trip where only the seats the prepaid return covers can be picked."""
	booking = frappe.get_doc(
		"Transport Booking", _get_booking_for_customer(booking_reference, customer_phone)
	)
	return _ok(return_seat_map_for(booking, schedule))


def return_seat_map_for(booking, schedule: str) -> dict:
	"""Seat map of ``schedule`` for a round trip's return: only the seats its tickets cover can
	be picked, and seats the booking already holds there can be kept."""
	tickets = round_trip.changeable_return_tickets(booking.name)
	if not tickets:
		raise round_trip.ReturnNotAllowed(_("There is no return left to book or change on this booking."))
	sched = frappe.get_doc("Transport Schedule", schedule)
	outbound = frappe.get_doc("Transport Schedule", booking.schedule)
	round_trip.check_return_schedule(outbound, sched, valid_until=booking.return_valid_until)
	ref = tickets[0]

	def covered(inv):
		return round_trip.seat_covered(sched, inv, ref.travel_class, ref.reference_fare)

	result = seat_map_data(sched, price=lambda inv: 0, selectable=covered)
	mine = {t.seat_number for t in tickets if t.schedule == sched.name and t.ticket_status == "Issued"}
	for seat in result["seats"]:
		if seat["seat_number"] in mine:
			seat["status"] = "Available"
			seat["mine"] = True
	return result


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def book_my_return(
	booking_reference: str, customer_phone: str, schedule: str, seat_numbers, hold_token: str, tickets=None
):
	"""Books the customer's open return, or moves the booked one, onto ``schedule``.

	Allowed until ``return_booking_cutoff_hours`` (12 h by default) before that trip and before the
	trip the return is currently booked on.
	"""
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	seat_numbers = _list(seat_numbers) or []
	ticket_names = _list(tickets)
	# Reference + phone authorised the customer; the engine runs as a system user like cancellations.
	session_user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		result = round_trip.book_return(
			booking,
			schedule,
			seat_numbers,
			ticket_names=ticket_names,
			hold_token=hold_token,
			by="Customer",
		)
	finally:
		frappe.set_user(session_user)
	return _ok(result, _("Your return is booked."))
