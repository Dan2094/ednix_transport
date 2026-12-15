"""Public booking REST API (guest-accessible).

All money amounts are computed server-side; the client only chooses a schedule,
seats and passenger details. Every guest endpoint is rate-limited per IP.
"""

import json

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, get_datetime, getdate, now_datetime

from ednix_transport.booking import round_trip
from ednix_transport.booking.fare_engine import calculate_seat_pricing
from ednix_transport.booking.reservation_engine import create_booking_from_holds
from ednix_transport.booking.seat_locking import (
	TripUnavailableError,
	assert_schedule_bookable,
	create_seat_holds,
	release_seat_holds_by_token,
)
from ednix_transport.website.terms import terms_required

PUBLIC_SCHEDULE_STATUSES = ("Open for Booking", "Scheduled")


def _ok(data, message="OK"):
	return {"success": True, "message": message, "data": data}


def _parse_json_list(value, label):
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			frappe.throw(_("{0} must be a JSON list.").format(label))
	if not isinstance(value, list):
		frappe.throw(_("{0} must be a list.").format(label))
	return value


def _assert_guest_checkout_allowed():
	if frappe.session.user == "Guest" and not frappe.db.get_single_value(
		"Transport Settings", "enable_guest_checkout"
	):
		frappe.throw(_("Please log in to book."), frappe.PermissionError)


def _get_public_schedule(schedule: str):
	"""A trip customers can still book; anything else raises TripUnavailableError."""
	if not schedule or not isinstance(schedule, str) or not frappe.db.exists("Transport Schedule", schedule):
		frappe.throw(trip_unavailable_message(), TripUnavailableError)
	sched = frappe.get_doc("Transport Schedule", schedule)
	try:
		assert_schedule_bookable(sched)
	except TripUnavailableError:
		frappe.clear_last_message()
		frappe.throw(trip_unavailable_message(), TripUnavailableError)
	return sched


def trip_unavailable_message() -> str:
	return _("This trip is no longer available. It may have departed, be fully booked or closed for booking.")


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def search_trips(
	origin_city: str | None = None, destination_city: str | None = None, departure_date: str | None = None
):
	schedule = frappe.qb.DocType("Transport Schedule")
	dep = frappe.qb.DocType("Bus Terminal").as_("dep")
	dest = frappe.qb.DocType("Bus Terminal").as_("dest")

	query = (
		frappe.qb.from_(schedule)
		.join(dep)
		.on(dep.name == schedule.departure_terminal)
		.join(dest)
		.on(dest.name == schedule.destination_terminal)
		.select(
			schedule.name,
			schedule.route,
			schedule.departure_terminal,
			schedule.destination_terminal,
			schedule.departure_datetime,
			schedule.estimated_arrival_datetime,
			schedule.travel_class,
			schedule.total_capacity,
			schedule.available_seats,
			schedule.status,
			dep.city.as_("departure_city"),
			dep.terminal_name.as_("departure_terminal_name"),
			dest.city.as_("destination_city"),
			dest.terminal_name.as_("destination_terminal_name"),
		)
		.where(schedule.booking_open == 1)
		.where(schedule.status.isin(PUBLIC_SCHEDULE_STATUSES))
		.where(schedule.departure_datetime > now_datetime())
		.where(Coalesce(schedule.booking_close_datetime, schedule.departure_datetime) > now_datetime())
		.orderby(schedule.departure_datetime)
		.limit(200)
	)
	if departure_date:
		day = getdate(departure_date)
		query = query.where(schedule.departure_datetime >= get_datetime(f"{day} 00:00:00")).where(
			schedule.departure_datetime <= get_datetime(f"{day} 23:59:59")
		)
	if origin_city:
		query = query.where(dep.city == origin_city.strip())
	if destination_city:
		query = query.where(dest.city == destination_city.strip())

	results = query.run(as_dict=True)
	if results:
		fares = frappe.get_all(
			"Schedule Fare",
			filters={"parenttype": "Transport Schedule", "parent": ["in", [r.name for r in results]]},
			fields=["parent", "travel_class", "fare", "currency", "price_includes_tax"],
		)
		fares_by_schedule = {}
		for fare in fares:
			fares_by_schedule.setdefault(fare.pop("parent"), []).append(fare)
		for r in results:
			r["fares"] = fares_by_schedule.get(r.name, [])

	return _ok(results)


def seat_map_data(sched, price=None, selectable=None) -> dict:
	"""Seat layout of a trip. ``price(inv)`` gives what the customer pays for a seat (default: the
	seat price, tax included); ``selectable(inv)`` can rule out seats beyond availability."""
	bus = frappe.get_cached_doc("Transport Bus", sched.bus)
	config = frappe.get_cached_doc("Bus Seat Configuration", bus.seat_configuration)
	inventory = frappe.get_all(
		"Schedule Seat Inventory",
		filters={"schedule": sched.name},
		fields=["name", "seat_number", "seat_class", "fare", "status"],
	)
	inv_map = {i.seat_number: i for i in inventory}
	price = price or (lambda inv: calculate_seat_pricing(sched, inv)["total_amount"])

	seats = []
	for seat in config.seats:
		inv = inv_map.get(seat.seat_number)
		free = bool(inv and inv.status == "Available" and (selectable is None or selectable(inv)))
		seats.append(
			{
				"seat_number": seat.seat_number,
				"row_number": seat.seat_row,
				"column_number": seat.seat_column,
				"seat_type": seat.seat_type,
				"seat_class": inv.seat_class if inv else seat.seat_class,
				"is_window": seat.is_window,
				"is_aisle": seat.is_aisle,
				# Customers only need to know whether a seat can be picked.
				"status": "Available" if free else "Unavailable",
				"fare": inv.fare if inv else 0,
				# What the customer pays for this seat, tax included.
				"price": price(inv) if inv else 0,
			}
		)

	return {
		"schedule": sched.name,
		"rows": config.grid_rows,
		"columns": config.grid_columns,
		"driver_position": config.driver_position,
		"available_seats": sched.available_seats,
		"booking_open": bool(sched.booking_open and sched.status in PUBLIC_SCHEDULE_STATUSES),
		"seats": seats,
	}


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=240, seconds=60)
def get_seat_map(schedule: str, return_of: str | None = None):
	"""Seat map of a trip. With ``return_of`` (the outbound trip), prices are those of the return
	leg of a round trip (round-trip discount applied) and the 12-hour rule is checked."""
	sched = _get_public_schedule(schedule)
	price = None
	if return_of:
		outbound = _get_public_schedule(return_of)
		round_trip.check_return_schedule(outbound, sched)
		discount = round_trip.get_settings().discount_percent
		price = lambda inv: round_trip.leg_pricing(sched, inv, discount)["total_amount"]  # noqa: E731
	return _ok(seat_map_data(sched, price))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=60)
def hold_seats(schedule: str, seat_numbers):
	_assert_guest_checkout_allowed()
	_get_public_schedule(schedule)
	seat_numbers = _parse_json_list(seat_numbers, "seat_numbers")
	session_id = frappe.session.sid if frappe.session.user != "Guest" else None
	result = create_seat_holds(schedule=schedule, seat_numbers=seat_numbers, session_id=session_id)
	return _ok(result, _("Seats held temporarily."))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=30, seconds=60)
def release_seats(schedule: str, hold_token: str):
	released = release_seat_holds_by_token(schedule=schedule, hold_token=hold_token)
	return _ok({"released_count": released}, _("Seat hold released."))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def create_booking(
	schedule: str,
	hold_token: str,
	passengers,
	customer_name: str,
	customer_phone: str,
	customer_email: str | None = None,
	journey_type: str | None = None,
	return_mode: str | None = None,
	return_schedule: str | None = None,
	return_hold_token: str | None = None,
	accept_terms=None,
):
	"""Books a one-way trip, or a round trip (``journey_type`` "Round Trip") with a dated return
	(``return_mode`` "Dated": ``return_schedule``, ``return_hold_token`` and a
	``return_seat_number`` per passenger) or an open return (``return_mode`` "Open")."""
	_assert_guest_checkout_allowed()
	_get_public_schedule(schedule)
	if terms_required() and not cint(accept_terms):
		frappe.throw(
			_("Please read and accept the terms and conditions to book."),
			title=_("Terms not accepted"),
		)
	passengers = _parse_json_list(passengers, "passengers")
	booking = create_booking_from_holds(
		schedule=schedule,
		hold_token=hold_token,
		passengers=passengers,
		customer_name=customer_name,
		customer_phone=customer_phone,
		customer_email=customer_email,
		booking_channel="Website",
		journey_type=journey_type or None,
		return_mode=return_mode or None,
		return_schedule=return_schedule or None,
		return_hold_token=return_hold_token or None,
	)
	if cint(accept_terms):
		booking.db_set("terms_accepted_at", now_datetime(), update_modified=False)
	return _ok(
		{
			"booking_reference": booking.name,
			"booking_status": booking.booking_status,
			"journey_type": booking.journey_type or "One Way",
			"return_mode": booking.return_mode,
			"return_valid_until": str(booking.return_valid_until) if booking.return_valid_until else None,
			"payment_status": booking.payment_status,
			"payment_deadline": str(booking.payment_deadline),
			"currency": booking.currency,
			"subtotal": booking.subtotal,
			"tax_amount": booking.tax_amount,
			"grand_total": booking.grand_total,
		},
		_("Booking created successfully."),
	)


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=10, seconds=60)
def track_booking(booking_reference: str, customer_phone: str):
	bk = frappe.db.get_value(
		"Transport Booking",
		{"name": (booking_reference or "").strip(), "customer_phone": (customer_phone or "").strip()},
		[
			"name",
			"schedule",
			"booking_status",
			"payment_status",
			"payment_deadline",
			"grand_total",
			"paid_amount",
			"outstanding_amount",
			"currency",
		],
		as_dict=True,
	)
	if not bk:
		frappe.throw(
			_("No booking found matching the supplied reference and phone number."), frappe.DoesNotExistError
		)

	bk["tickets"] = frappe.get_all(
		"Transport Ticket",
		filters={"booking": bk.name},
		fields=[
			"name",
			"leg",
			"passenger_name",
			"schedule",
			"seat_number",
			"ticket_status",
			"boarding_status",
			"return_valid_until",
			"total_amount",
		],
		order_by="leg asc, passenger_number asc, seat_number asc",
	)
	return _ok(bk)
