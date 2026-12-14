"""Round trips: dated and open returns.

A round trip is one booking with a ticket per passenger and per leg, all paid together.

* **Dated return**: the customer picks the return trip and seats while booking. The return
  seats are held with the outbound ones and sold when the booking is paid.
* **Open return**: the return is paid now; the ticket stays ``Open`` (no trip, no seat) until the
  customer chooses a trip, online or at an agency, within the validity period.

Booking or changing a return is only allowed on a trip that leaves at least
``return_booking_cutoff_hours`` (default 12) later. A return must also leave after the outbound
trip arrives, from the outbound destination city back to the origin city.

The return ticket is invoiced with the outbound ones, so cancellations, credit notes and refunds
work on it like on any ticket.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, cint, flt, get_datetime, getdate, now_datetime, nowdate

from ednix_transport.booking.fare_engine import (
	calculate_seat_pricing,
	get_currency_precision,
	get_fare_row,
	get_tax_template_rate,
)
from ednix_transport.booking.seat_locking import (
	SeatUnavailableError,
	assert_schedule_bookable,
	hash_token,
	lock_inventory_rows,
	normalize_seat_number,
)

ROUND_TRIP = "Round Trip"
ONE_WAY = "One Way"
RETURN_MODES = ("Dated", "Open")
RETURN_CHANGE_STATUSES = ("Open", "Issued")


class ReturnNotAllowed(frappe.ValidationError):
	http_status_code = 409


# --------------------------------------------------------------------------- settings


def get_settings() -> frappe._dict:
	s = frappe.get_cached_doc("Transport Settings")
	return frappe._dict(
		enabled=bool(cint(s.enable_round_trips)),
		allow_open=bool(cint(s.allow_open_returns)),
		discount_percent=min(100.0, max(0.0, flt(s.round_trip_discount_percent))),
		cutoff_hours=max(0.0, flt(s.return_booking_cutoff_hours)),
		validity_days=max(1, cint(s.open_return_validity_days) or 90),
	)


# --------------------------------------------------------------------------- locking


def lock_schedules(schedule_names) -> None:
	"""Like seat_locking.lock_schedule for several trips at once.

	Commits, then locks all the schedule rows in name order as the first statement of the new
	transaction, so two round trips over the same pair of trips can never deadlock.
	"""
	names = sorted({n for n in schedule_names if n})
	frappe.db.commit()
	placeholders = ", ".join(["%s"] * len(names))
	found = frappe.db.sql(
		f"SELECT name FROM `tabTransport Schedule` WHERE name IN ({placeholders}) ORDER BY name FOR UPDATE",
		names,
	)
	if len(found) != len(names):
		frappe.throw(_("Schedule not found."), frappe.DoesNotExistError)


def booking_schedules(booking_name: str) -> list[str]:
	"""Every trip a booking holds or sold seats on: outbound plus return legs and return tickets."""
	names = {frappe.db.get_value("Transport Booking", booking_name, "schedule")}
	names.update(
		frappe.get_all(
			"Booking Return Leg",
			filters={"parent": booking_name, "parenttype": "Transport Booking", "schedule": ["is", "set"]},
			pluck="schedule",
		)
	)
	names.update(
		frappe.get_all(
			"Transport Ticket",
			filters={"booking": booking_name, "leg": "Return", "schedule": ["is", "set"]},
			pluck="schedule",
		)
	)
	return sorted(n for n in names if n)


# --------------------------------------------------------------------------- rules


def _city(terminal: str) -> str:
	return frappe.get_cached_value("Bus Terminal", terminal, "city")


def return_cities(outbound_sched) -> tuple[str, str]:
	"""(from, to) of the return: the outbound destination city back to the origin city."""
	return _city(outbound_sched.destination_terminal), _city(outbound_sched.departure_terminal)


def earliest_return_departure(outbound_sched, now=None):
	"""A return must leave after the cutoff and after the outbound trip arrives."""
	now = now or now_datetime()
	cutoff = add_to_date(now, hours=get_settings().cutoff_hours)
	arrival = get_datetime(outbound_sched.estimated_arrival_datetime)
	return max(cutoff, arrival)


def open_return_valid_until(outbound_sched):
	return getdate(add_days(get_datetime(outbound_sched.departure_datetime), get_settings().validity_days))


def check_return_schedule(outbound_sched, return_sched, valid_until=None, now=None) -> None:
	"""Raises ReturnNotAllowed unless ``return_sched`` can carry the return of ``outbound_sched``."""
	now = now or now_datetime()
	assert_schedule_bookable(return_sched)
	from_city, to_city = return_cities(outbound_sched)
	if (_city(return_sched.departure_terminal), _city(return_sched.destination_terminal)) != (
		from_city,
		to_city,
	):
		raise ReturnNotAllowed(_("The return must go from {0} to {1}.").format(from_city, to_city))
	departure = get_datetime(return_sched.departure_datetime)
	cutoff = get_settings().cutoff_hours
	if departure < add_to_date(now, hours=cutoff):
		raise ReturnNotAllowed(
			_("Return seats must be booked at least {0} hours before the return departure.").format(
				_fmt_hours(cutoff)
			)
		)
	if departure <= get_datetime(outbound_sched.estimated_arrival_datetime):
		raise ReturnNotAllowed(_("The return must leave after the outbound trip arrives."))
	if valid_until and getdate(departure) > getdate(valid_until):
		raise ReturnNotAllowed(
			_("This open return is valid until {0}.").format(frappe.format(valid_until, "Date"))
		)


def _fmt_hours(hours: float) -> str:
	return str(int(hours)) if float(hours).is_integer() else str(hours)


# --------------------------------------------------------------------------- pricing


def leg_pricing(schedule_doc, seat_like, discount_percent: float) -> dict:
	"""Price of a return leg: the seat price with the round-trip discount taken off the net fare.

	Mirrors how the invoice computes tax (on net minus discount), so booking and invoice agree.
	"""
	base = calculate_seat_pricing(schedule_doc, seat_like)
	precision = get_currency_precision(base["currency"])
	rate = get_tax_template_rate(base["tax_template"]) if base["tax_template"] else 0.0
	net = flt(base["fare"], precision)
	discount = flt(net * flt(discount_percent) / 100.0, precision)
	tax = flt((net - discount) * rate / 100.0, precision) if rate else 0.0
	return {
		"fare": net,
		"discount": discount,
		"tax_template": base["tax_template"],
		"tax_amount": tax,
		"total_amount": flt(net - discount + tax, precision),
		"currency": base["currency"],
	}


def open_return_quote(outbound_sched, travel_class: str) -> dict:
	"""Price of an open return in ``travel_class``, from the outbound trip's class fare."""
	fare_row = get_fare_row(outbound_sched, travel_class)
	seat_like = frappe._dict(fare=flt(fare_row.fare), seat_class=travel_class)
	pricing = leg_pricing(outbound_sched, seat_like, get_settings().discount_percent)
	pricing["reference_fare"] = flt(fare_row.fare)
	return pricing


def seat_covered(return_sched, inv_row, travel_class: str, reference_fare: float) -> bool:
	"""Whether a prepaid return covers this seat: same class, and no extra charge beyond what was paid."""
	if (inv_row.seat_class or travel_class) != travel_class:
		return False
	base = flt(get_fare_row(return_sched, travel_class).fare)
	return flt(inv_row.fare) <= max(base, flt(reference_fare)) + 1e-9


# --------------------------------------------------------------------------- booking time


def parse_request(
	journey_type, return_mode, return_schedule, return_hold_token, raw_passengers
) -> dict | None:
	"""Validates the round-trip part of a booking request. None for a one-way booking."""
	journey_type = journey_type or ONE_WAY
	if journey_type == ONE_WAY:
		return None
	if journey_type != ROUND_TRIP:
		frappe.throw(_("Invalid journey type {0}.").format(journey_type))
	settings = get_settings()
	if not settings.enabled:
		raise ReturnNotAllowed(_("Round trips are not sold online at the moment."))
	if return_mode not in RETURN_MODES:
		frappe.throw(_("Choose a dated or an open return."))
	if return_mode == "Open":
		if not settings.allow_open:
			raise ReturnNotAllowed(_("Open returns are not available. Choose a return date."))
		return {"mode": "Open"}
	if not return_schedule or not return_hold_token:
		frappe.throw(_("Choose your return trip and seats."))
	seats = [normalize_seat_number((p or {}).get("return_seat_number")) for p in raw_passengers]
	if any(not s for s in seats):
		frappe.throw(_("Choose a return seat for every passenger."))
	if len(set(seats)) != len(seats):
		frappe.throw(_("A return seat cannot be given to two passengers."))
	return {"mode": "Dated", "schedule": return_schedule, "hold_token": return_hold_token, "seats": seats}


def lock_dated_return(request: dict, outbound_sched, now) -> tuple:
	"""Checks the return trip and locks its held seats. Caller holds both schedule locks."""
	rsched = frappe.get_doc("Transport Schedule", request["schedule"])
	check_return_schedule(outbound_sched, rsched, now=now)
	holds = frappe.db.sql(
		"""
		SELECT name, seat_number, expires_at, booking
		FROM `tabSeat Hold`
		WHERE schedule = %s AND hold_token_hash = %s AND status = 'Active'
		ORDER BY seat_number ASC
		FOR UPDATE
		""",
		(rsched.name, hash_token(request["hold_token"])),
		as_dict=True,
	)
	if not holds:
		raise SeatUnavailableError(
			_("Your return seat reservation has expired. Choose the return seats again.")
		)
	if any(h.booking for h in holds):
		raise SeatUnavailableError(_("This return seat hold has already been used for a booking."))
	hold_by_seat = {}
	for h in holds:
		if get_datetime(h.expires_at) <= now:
			raise SeatUnavailableError(_("Return seat hold for seat {0} has expired.").format(h.seat_number))
		hold_by_seat[h.seat_number] = h.name
	if sorted(request["seats"]) != sorted(hold_by_seat):
		frappe.throw(
			_("Return seats must match the held seats ({0}).").format(", ".join(sorted(hold_by_seat)))
		)
	inventory = {r.seat_number: r for r in lock_inventory_rows(rsched.name, request["seats"])}
	for seat, hold_name in hold_by_seat.items():
		inv = inventory.get(seat)
		if not inv or inv.status != "Held" or inv.active_hold != hold_name:
			raise SeatUnavailableError(_("Return seat {0} is no longer held for you.").format(seat))
	return rsched, hold_by_seat, inventory, [h.expires_at for h in holds]


def add_return_legs(booking, outbound_sched, request, passengers, outbound_inventory, dated=None) -> set:
	"""Fills the round-trip fields and return legs of a new booking. Returns the tax templates used."""
	settings = get_settings()
	from_city, to_city = return_cities(outbound_sched)
	booking.journey_type = ROUND_TRIP
	booking.return_mode = request["mode"]
	booking.return_from_city = from_city
	booking.return_to_city = to_city
	templates = set()
	for idx, pax in enumerate(passengers, start=1):
		out_inv = outbound_inventory[pax["seat_number"]]
		travel_class = out_inv.seat_class
		if request["mode"] == "Open":
			pricing = open_return_quote(outbound_sched, travel_class)
			row = {
				"passenger_number": idx,
				"travel_class": travel_class,
				"reference_fare": pricing["reference_fare"],
				"status": "Open",
			}
		else:
			rsched, hold_by_seat, inventory, _expiries = dated
			seat = request["seats"][idx - 1]
			inv = inventory[seat]
			pricing = leg_pricing(rsched, inv, settings.discount_percent)
			row = {
				"passenger_number": idx,
				"travel_class": inv.seat_class,
				"schedule": rsched.name,
				"seat_inventory": inv.name,
				"seat_number": seat,
				"reference_fare": flt(inv.fare),
				"hold_reference": hold_by_seat[seat],
				"status": "Held",
			}
		templates.add(pricing["tax_template"])
		row.update(
			{k: pricing[k] for k in ("fare", "discount", "tax_template", "tax_amount", "total_amount")}
		)
		booking.append("return_legs", row)
	# Also limits how far a dated return can later be moved.
	booking.return_valid_until = open_return_valid_until(outbound_sched)
	if request["mode"] == "Dated":
		booking.return_schedule = dated[0].name
	return templates


def convert_return_holds(booking) -> None:
	"""Held dated return seats become Sold when the booking is paid (caller holds the locks)."""
	held = [leg for leg in booking.get("return_legs") or [] if leg.status == "Held" and leg.schedule]
	by_schedule: dict[str, list] = {}
	for leg in held:
		by_schedule.setdefault(leg.schedule, []).append(leg)
	for schedule, legs in by_schedule.items():
		inv_map = {r.seat_number: r for r in lock_inventory_rows(schedule, [leg.seat_number for leg in legs])}
		for leg in legs:
			inv = inv_map.get(leg.seat_number)
			if not inv:
				frappe.throw(_("Inventory record missing for return seat {0}.").format(leg.seat_number))
			if inv.status == "Sold" and inv.booking != booking.name:
				raise SeatUnavailableError(
					_("Return seat {0} was already sold to another booking.").format(leg.seat_number)
				)
			if inv.status == "Blocked":
				raise SeatUnavailableError(_("Return seat {0} has been blocked.").format(leg.seat_number))
			if inv.status == "Held" and inv.active_hold != leg.hold_reference:
				hold = (
					frappe.db.get_value("Seat Hold", inv.active_hold, ["status", "expires_at"], as_dict=True)
					if inv.active_hold
					else None
				)
				if hold and hold.status == "Active" and get_datetime(hold.expires_at) > now_datetime():
					raise SeatUnavailableError(
						_("Return seat {0} is held under a different reservation.").format(leg.seat_number)
					)
			frappe.db.set_value(
				"Schedule Seat Inventory",
				inv.name,
				{"status": "Sold", "active_hold": None, "booking": booking.name},
				update_modified=False,
			)
			if leg.hold_reference:
				frappe.db.set_value(
					"Seat Hold", leg.hold_reference, "status", "Converted", update_modified=False
				)
			leg.db_set("status", "Confirmed", update_modified=False)
		frappe.get_doc("Transport Schedule", schedule).sync_available_seats()


def cancel_unsold_legs(booking) -> None:
	for leg in booking.get("return_legs") or []:
		if leg.status in ("Held", "Open"):
			leg.db_set("status", "Cancelled", update_modified=False)


# --------------------------------------------------------------------------- choosing / changing the return


def return_options(booking_name: str, date: str | None = None) -> dict:
	"""Trips a booking's return can be booked on, for one day (default: the first possible day)."""
	booking = frappe.get_doc("Transport Booking", booking_name)
	if booking.journey_type != ROUND_TRIP:
		raise ReturnNotAllowed(_("Booking {0} is not a round trip.").format(booking.name))
	outbound = frappe.get_doc("Transport Schedule", booking.schedule)
	earliest = earliest_return_departure(outbound)
	from ednix_transport.website.data import search_schedules

	day = getdate(date) if date else getdate(earliest)
	if day < getdate(earliest):
		day = getdate(earliest)
	result = search_schedules(booking.return_from_city, booking.return_to_city, str(day))
	tickets = _return_tickets(booking.name)
	classes = {t.travel_class for t in tickets if t.ticket_status in RETURN_CHANGE_STATUSES}
	valid_until = getdate(booking.return_valid_until) if booking.return_valid_until else None
	trips = []
	for trip in result["trips"]:
		dep = get_datetime(trip["departure_datetime"])
		if dep < earliest or (valid_until and getdate(dep) > valid_until):
			continue
		if classes and not classes & {c["travel_class"] for c in trip.get("classes", [])}:
			continue
		trips.append(trip)
	result["trips"] = trips
	result["earliest_departure"] = str(earliest)
	result["valid_until"] = str(valid_until) if valid_until else None
	result["cutoff_hours"] = get_settings().cutoff_hours
	return result


def _return_tickets(booking_name: str) -> list:
	return frappe.get_all(
		"Transport Ticket",
		filters={"booking": booking_name, "leg": "Return"},
		fields=[
			"name",
			"passenger_number",
			"passenger_name",
			"travel_class",
			"schedule",
			"seat_number",
			"ticket_status",
			"boarding_status",
			"reference_fare",
			"return_valid_until",
		],
		order_by="passenger_number asc",
	)


def changeable_return_tickets(booking_name: str, now=None) -> list:
	"""Return tickets that can still be booked (Open, valid) or moved (Issued, cutoff not passed)."""
	now = now or now_datetime()
	cutoff = get_settings().cutoff_hours
	out = []
	for t in _return_tickets(booking_name):
		if t.boarding_status != "Not Boarded":
			continue
		if t.ticket_status == "Open":
			if t.return_valid_until and getdate(t.return_valid_until) < getdate(nowdate()):
				continue
			out.append(t)
		elif t.ticket_status == "Issued" and t.schedule:
			dep = get_datetime(frappe.db.get_value("Transport Schedule", t.schedule, "departure_datetime"))
			if dep >= add_to_date(now, hours=cutoff):
				out.append(t)
	return out


def book_return(
	booking_name: str,
	schedule: str,
	seat_numbers: list[str],
	ticket_names: list[str] | None = None,
	hold_token: str | None = None,
	by: str = "Customer",
) -> dict:
	"""Puts return tickets on ``schedule``: books an open return, or moves a booked one.

	``seat_numbers`` are given in the order of ``ticket_names`` (default: every changeable return
	ticket, by passenger). Customers pass the ``hold_token`` of the seats they held; agents may
	assign free seats directly. Runs under the locks of every trip involved.
	"""
	seat_numbers = [normalize_seat_number(s) for s in seat_numbers or []]
	if any(not s for s in seat_numbers) or len(set(seat_numbers)) != len(seat_numbers):
		frappe.throw(_("Choose one different seat for each passenger."))

	current = set(booking_schedules(booking_name))
	lock_schedules(current | {schedule})
	booking = frappe.get_doc("Transport Booking", booking_name, for_update=True)
	if booking.journey_type != ROUND_TRIP:
		raise ReturnNotAllowed(_("Booking {0} is not a round trip.").format(booking.name))
	if booking.booking_status not in ("Confirmed", "Partially Cancelled"):
		raise ReturnNotAllowed(_("The return can be booked once the booking is paid."))

	now = now_datetime()
	allowed = {t.name: t for t in changeable_return_tickets(booking.name, now)}
	if ticket_names:
		ticket_names = list(dict.fromkeys(ticket_names))
		blocked = [t for t in ticket_names if t not in allowed]
		if blocked:
			raise ReturnNotAllowed(
				_(
					"Ticket {0} cannot be changed: returns must be booked or changed at least {1} hours before departure."
				).format(", ".join(blocked), _fmt_hours(get_settings().cutoff_hours))
			)
	else:
		ticket_names = list(allowed)
	if not ticket_names:
		raise ReturnNotAllowed(_("There is no return left to book or change on this booking."))
	if len(ticket_names) != len(seat_numbers):
		frappe.throw(_("Choose {0} seat(s), one per passenger.").format(len(ticket_names)))

	outbound = frappe.get_doc("Transport Schedule", booking.schedule)
	target = frappe.get_doc("Transport Schedule", schedule)
	check_return_schedule(outbound, target, valid_until=booking.return_valid_until, now=now)

	inventory = {r.seat_number: r for r in lock_inventory_rows(target.name, seat_numbers)}
	holds = {}
	if hold_token:
		for h in frappe.db.sql(
			"""SELECT name, seat_number, expires_at, booking FROM `tabSeat Hold`
			WHERE schedule = %s AND hold_token_hash = %s AND status = 'Active' FOR UPDATE""",
			(target.name, hash_token(hold_token)),
			as_dict=True,
		):
			if not h.booking and get_datetime(h.expires_at) > now:
				holds[h.seat_number] = h.name
	elif by == "Customer":
		frappe.throw(_("Your seat reservation has expired. Choose the seats again."))

	pairs = []
	for ticket_name, seat in zip(ticket_names, seat_numbers, strict=True):
		tkt = allowed[ticket_name]
		inv = inventory.get(seat)
		if not inv:
			frappe.throw(_("Seat {0} does not exist on this trip.").format(seat))
		same_seat = tkt.ticket_status == "Issued" and tkt.schedule == target.name and tkt.seat_number == seat
		if not same_seat:
			if hold_token:
				if inv.status != "Held" or inv.active_hold != holds.get(seat):
					raise SeatUnavailableError(_("Seat {0} is no longer held for you.").format(seat))
			elif inv.status != "Available":
				raise SeatUnavailableError(_("Seat {0} is not available.").format(seat))
		if not seat_covered(target, inv, tkt.travel_class, tkt.reference_fare):
			raise ReturnNotAllowed(
				_("Seat {0} is not included in this return ({1} class, no extra seat charge).").format(
					seat, tkt.travel_class
				)
			)
		pairs.append((tkt, inv, same_seat))

	changed_schedules = {target.name}
	for tkt, inv, same_seat in pairs:
		if same_seat:
			continue
		if tkt.ticket_status == "Issued" and tkt.schedule:
			_free_seat(tkt.schedule, tkt.seat_number, booking.name)
			changed_schedules.add(tkt.schedule)
		frappe.db.set_value(
			"Schedule Seat Inventory",
			inv.name,
			{"status": "Sold", "active_hold": None, "booking": booking.name},
			update_modified=False,
		)
		if holds.get(inv.seat_number):
			frappe.db.set_value(
				"Seat Hold",
				holds[inv.seat_number],
				{"status": "Converted", "booking": booking.name},
				update_modified=False,
			)
		frappe.db.set_value(
			"Transport Ticket",
			tkt.name,
			{
				"schedule": target.name,
				"route": target.route,
				"seat_number": inv.seat_number,
				"ticket_status": "Issued",
			},
			update_modified=False,
		)
		for leg in booking.return_legs:
			if leg.ticket == tkt.name:
				leg.db_set(
					{
						"schedule": target.name,
						"seat_inventory": inv.name,
						"seat_number": inv.seat_number,
						"status": "Confirmed",
					},
					update_modified=False,
				)

	for name in changed_schedules:
		frappe.get_doc("Transport Schedule", name).sync_available_seats()
	booking.db_set("return_schedule", target.name, update_modified=False)
	booking.add_comment(
		"Info",
		_("Return booked by {0} on {1} ({2}): {3}").format(
			by,
			target.name,
			frappe.format(target.departure_datetime, "Datetime"),
			", ".join(f"{t.passenger_name} → {i.seat_number}" for t, i, _s in pairs),
		),
	)
	frappe.db.commit()
	return {
		"booking": booking.name,
		"schedule": target.name,
		"departure_datetime": str(target.departure_datetime),
		"tickets": [{"ticket": t.name, "seat_number": i.seat_number} for t, i, _s in pairs],
	}


def _free_seat(schedule: str, seat_number: str, booking_name: str) -> None:
	for inv in lock_inventory_rows(schedule, [seat_number]):
		if inv.status == "Sold" and inv.booking == booking_name:
			frappe.db.set_value(
				"Schedule Seat Inventory",
				inv.name,
				{"status": "Available", "booking": None, "active_hold": None},
				update_modified=False,
			)


def reopen_return_tickets_for_schedule(schedule_name: str, reason: str | None = None) -> list[str]:
	"""When the operator cancels a trip, return tickets on it go back to Open so the passengers can
	choose another trip (or cancel for a refund). Caller holds the schedule lock."""
	tickets = frappe.get_all(
		"Transport Ticket",
		filters={"schedule": schedule_name, "leg": "Return", "ticket_status": "Issued"},
		fields=["name", "booking", "seat_number", "return_valid_until"],
	)
	for t in tickets:
		_free_seat(schedule_name, t.seat_number, t.booking)
		updates = {"schedule": None, "route": None, "seat_number": None, "ticket_status": "Open"}
		# Keep at least a week to rebook after a disruption.
		floor = getdate(add_days(nowdate(), 7))
		if not t.return_valid_until or getdate(t.return_valid_until) < floor:
			updates["return_valid_until"] = floor
		frappe.db.set_value("Transport Ticket", t.name, updates, update_modified=False)
		frappe.db.sql(
			"""UPDATE `tabBooking Return Leg` SET schedule = NULL, seat_inventory = NULL, seat_number = NULL,
			status = 'Open' WHERE ticket = %s""",
			(t.name,),
		)
		booking = frappe.get_doc("Transport Booking", t.booking)
		if not booking.return_valid_until or getdate(booking.return_valid_until) < floor:
			booking.db_set("return_valid_until", floor, update_modified=False)
		booking.add_comment(
			"Info",
			_("Return trip {0} was cancelled by the operator; ticket {1} is open again. {2}").format(
				schedule_name, t.name, reason or ""
			),
		)
	if tickets:
		frappe.get_doc("Transport Schedule", schedule_name).sync_available_seats()
	return [t.name for t in tickets]


# --------------------------------------------------------------------------- expiry


def expire_open_returns() -> int:
	"""Daily job: open returns past their validity expire. With revenue on trip completion, their
	prepaid revenue is released (it would otherwise stay deferred forever)."""
	tickets = frappe.get_all(
		"Transport Ticket",
		filters={"leg": "Return", "ticket_status": "Open", "return_valid_until": ["<", nowdate()]},
		fields=["name", "booking", "company"],
		limit=500,
	)
	from ednix_transport.accounting.revenue_recognition import recognise_ticket_revenue

	for t in tickets:
		frappe.db.set_value("Transport Ticket", t.name, "ticket_status", "Expired", update_modified=False)
		frappe.db.sql("UPDATE `tabBooking Return Leg` SET status = 'Cancelled' WHERE ticket = %s", (t.name,))
		recognise_ticket_revenue(t.company, [t.name], _("Unused open return {0} expired").format(t.name))
		frappe.get_doc("Transport Booking", t.booking).add_comment(
			"Info", _("Open return ticket {0} expired unused.").format(t.name)
		)
		frappe.db.commit()
	return len(tickets)
