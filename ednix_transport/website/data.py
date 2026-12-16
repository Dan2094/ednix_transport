"""Read-only queries behind the booking website. All guest-safe: no customer data."""

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime, nowdate

from ednix_transport.booking.fare_engine import (
	get_currency_precision,
	get_tax_template_rate,
	ticket_tax_template,
)

PUBLIC_SCHEDULE_STATUSES = ("Open for Booking", "Scheduled")
SEARCH_WINDOW_DAYS = 14


# --------------------------------------------------------------------------- cities & routes


def list_cities() -> list[str]:
	return frappe.get_all(
		"Bus Terminal", filters={"enabled": 1}, pluck="city", distinct=True, order_by="city asc"
	)


TRIP_DATES_WINDOW_DAYS = 90
TRIP_DATES_PER_ROUTE = 6


def upcoming_trip_dates() -> dict:
	"""The next days with bookable seats, per city pair and over all routes.

	``{"routes": {"Yaoundé|Douala": ["2026-12-16", ...]}, "any": [...]}``: the search
	form picks the closest one when a route is chosen and shows them as quick dates."""
	schedule, query = _schedule_query()
	window_end = add_days(getdate(nowdate()), TRIP_DATES_WINDOW_DAYS)
	rows = (
		query.where(schedule.available_seats > 0)
		.where(schedule.departure_datetime < get_datetime(f"{window_end} 00:00:00"))
		.limit(2000)
		.run(as_dict=True)
	)
	routes: dict[str, list[str]] = {}
	any_route: list[str] = []
	for r in rows:  # ordered by departure
		day = str(get_datetime(r.departure_datetime).date())
		key = f"{r.from_city}|{r.to_city}"
		days = routes.setdefault(key, [])
		if day not in days and len(days) < TRIP_DATES_PER_ROUTE:
			days.append(day)
		if day not in any_route and len(any_route) < TRIP_DATES_PER_ROUTE:
			any_route.append(day)
	return {"routes": routes, "any": any_route}


def _gross_price(fare_row, company: str, precision: int) -> float:
	template = ticket_tax_template(fare_row, company)
	rate = get_tax_template_rate(template) if template else 0.0
	if rate and not cint(fare_row.price_includes_tax):
		return flt(flt(fare_row.fare) * (1 + rate / 100), precision)
	return flt(fare_row.fare, precision)


def _schedule_query():
	schedule = frappe.qb.DocType("Transport Schedule")
	dep = frappe.qb.DocType("Bus Terminal").as_("dep")
	dest = frappe.qb.DocType("Bus Terminal").as_("dest")
	now = now_datetime()
	return schedule, (
		frappe.qb.from_(schedule)
		.join(dep)
		.on(dep.name == schedule.departure_terminal)
		.join(dest)
		.on(dest.name == schedule.destination_terminal)
		.select(
			schedule.name,
			schedule.company,
			schedule.route,
			schedule.travel_class,
			schedule.departure_datetime,
			schedule.estimated_arrival_datetime,
			schedule.total_capacity,
			schedule.available_seats,
			dep.city.as_("from_city"),
			dep.terminal_name.as_("from_terminal"),
			dep.address.as_("from_address"),
			dest.city.as_("to_city"),
			dest.terminal_name.as_("to_terminal"),
			dest.address.as_("to_address"),
		)
		.where(schedule.booking_open == 1)
		.where(schedule.status.isin(PUBLIC_SCHEDULE_STATUSES))
		.where(schedule.departure_datetime > now)
		.where(Coalesce(schedule.booking_close_datetime, schedule.departure_datetime) > now)
		.orderby(schedule.departure_datetime)
	)


def _decorate(rows: list[dict]) -> list[dict]:
	if not rows:
		return rows
	fares = frappe.get_all(
		"Schedule Fare",
		filters={"parenttype": "Transport Schedule", "parent": ["in", [r.name for r in rows]]},
		fields=["parent", "travel_class", "fare", "currency", "tax_template", "price_includes_tax"],
	)
	by_schedule: dict[str, list] = {}
	for fare in fares:
		by_schedule.setdefault(fare.parent, []).append(fare)
	for r in rows:
		currency = (by_schedule.get(r.name) or [frappe._dict(currency=None)])[0].currency
		precision = get_currency_precision(currency)
		classes = []
		for fare in by_schedule.get(r.name, []):
			classes.append(
				{"travel_class": fare.travel_class, "price": _gross_price(fare, r.company, precision)}
			)
		classes.sort(key=lambda c: c["price"])
		dep, arr = get_datetime(r.departure_datetime), get_datetime(r.estimated_arrival_datetime)
		r.update(
			{
				"classes": classes,
				"price_from": classes[0]["price"] if classes else None,
				"currency": currency,
				"duration_minutes": int((arr - dep).total_seconds() // 60),
				"date": str(dep.date()),
				"departure_time": dep.strftime("%H:%M"),
				"arrival_time": arr.strftime("%H:%M"),
				"arrives_next_day": arr.date() > dep.date(),
				"departure_datetime": str(dep),
				"estimated_arrival_datetime": str(arr),
				"seats_left": cint(r.available_seats),
			}
		)
		r.pop("company", None)
	return rows


def search_schedules(from_city: str | None, to_city: str | None, date: str | None = None) -> dict:
	"""Trips on the chosen day, plus the cheapest price per day for the next two weeks."""
	schedule, query = _schedule_query()
	dep = frappe.qb.DocType("Bus Terminal").as_("dep")
	dest = frappe.qb.DocType("Bus Terminal").as_("dest")
	if from_city:
		query = query.where(dep.city == from_city.strip())
	if to_city:
		query = query.where(dest.city == to_city.strip())
	start = getdate(date) if date else getdate(nowdate())
	if start < getdate(nowdate()):
		start = getdate(nowdate())
	window_end = add_days(start, SEARCH_WINDOW_DAYS)
	query = query.where(schedule.departure_datetime < get_datetime(f"{window_end} 00:00:00"))
	rows = _decorate(query.limit(500).run(as_dict=True))

	days: dict[str, dict] = {}
	for offset in range(SEARCH_WINDOW_DAYS):
		day = str(add_days(start, offset))
		days[day] = {"date": day, "trips": 0, "price_from": None}
	for r in rows:
		d = days.get(r["date"])
		if not d or not r["seats_left"]:
			continue
		d["trips"] += 1
		if r["price_from"] is not None and (d["price_from"] is None or r["price_from"] < d["price_from"]):
			d["price_from"] = r["price_from"]

	selected = str(start)
	return {
		"date": selected,
		"from_city": from_city,
		"to_city": to_city,
		"trips": [r for r in rows if r["date"] == selected],
		"days": list(days.values()),
	}


def popular_routes(limit: int = 6) -> list[dict]:
	"""Routes with upcoming departures in the next 14 days, cheapest price first."""
	schedule, query = _schedule_query()
	query = query.where(
		schedule.departure_datetime < get_datetime(f"{add_days(nowdate(), SEARCH_WINDOW_DAYS)} 00:00:00")
	)
	rows = _decorate(query.limit(1000).run(as_dict=True))
	routes: dict[tuple, dict] = {}
	for r in rows:
		key = (r["from_city"], r["to_city"])
		item = routes.setdefault(
			key,
			{
				"from_city": r["from_city"],
				"to_city": r["to_city"],
				"departures": 0,
				"price_from": None,
				"currency": r["currency"],
				"duration_minutes": r["duration_minutes"],
				"next_departure": r["departure_datetime"],
			},
		)
		item["departures"] += 1
		if r["price_from"] is not None and (
			item["price_from"] is None or r["price_from"] < item["price_from"]
		):
			item["price_from"] = r["price_from"]
	return sorted(routes.values(), key=lambda x: -x["departures"])[:limit]


def get_public_schedule(name: str) -> dict | None:
	schedule, query = _schedule_query()
	rows = _decorate(query.where(schedule.name == name).run(as_dict=True))
	return rows[0] if rows else None


def unavailable_trip(name: str | None, limit: int = 3) -> dict:
	"""For the "trip not available" page: the trip's cities (whatever its state) and the next
	trips still on sale on the same route, so the customer can book another one in a tap."""
	info = {"from_city": None, "to_city": None, "alternatives": []}
	if not name or not isinstance(name, str) or len(name) > 140:
		return info
	row = frappe.db.get_value(
		"Transport Schedule", name, ["departure_terminal", "destination_terminal"], as_dict=True
	)
	if not row:
		return info
	info["from_city"] = frappe.db.get_value("Bus Terminal", row.departure_terminal, "city")
	info["to_city"] = frappe.db.get_value("Bus Terminal", row.destination_terminal, "city")
	if info["from_city"] and info["to_city"]:
		schedule, query = _schedule_query()
		dep = frappe.qb.DocType("Bus Terminal").as_("dep")
		dest = frappe.qb.DocType("Bus Terminal").as_("dest")
		query = (
			query.where(dep.city == info["from_city"])
			.where(dest.city == info["to_city"])
			.where(schedule.name != name)
			.where(schedule.available_seats > 0)
		)
		info["alternatives"] = _decorate(query.limit(limit).run(as_dict=True))
	return info


# --------------------------------------------------------------------------- round trips


def round_trip_config() -> dict:
	from ednix_transport.booking import round_trip

	s = round_trip.get_settings()
	return {
		"enabled": s.enabled,
		"allow_open": s.enabled and s.allow_open,
		"discount_percent": _num(s.discount_percent),
		"cutoff_hours": _num(s.cutoff_hours),
		"validity_days": s.validity_days,
	}


def _discounted(price, percent: float, precision: int):
	# Tax is charged on the discounted net fare, so the gross price falls by the same percentage.
	return None if price is None else flt(flt(price) * (100 - flt(percent)) / 100, precision)


def open_return_prices(schedule_name: str) -> dict:
	"""{travel class: price of an open return}, from the outbound trip's class fares."""
	from ednix_transport.booking import round_trip

	sched = frappe.get_doc("Transport Schedule", schedule_name)
	return {
		row.travel_class: round_trip.open_return_quote(sched, row.travel_class)["total_amount"]
		for row in sched.fares
	}


def search_return_trips(outbound_name: str, date: str | None = None, classes=None, valid_until=None) -> dict:
	"""Trips that can carry the return of ``outbound_name`` on one day, at return-leg prices.

	Only trips leaving after the outbound arrival and at least the cutoff (12 h by default)
	from now are listed; with ``valid_until``, none after that day.
	"""
	from ednix_transport.booking import round_trip

	outbound = frappe.get_doc("Transport Schedule", outbound_name)
	from_city, to_city = round_trip.return_cities(outbound)
	earliest = round_trip.earliest_return_departure(outbound)
	day = getdate(date) if date else getdate(earliest)
	if day < getdate(earliest):
		day = getdate(earliest)
	result = search_schedules(from_city, to_city, str(day))
	percent = round_trip.get_settings().discount_percent
	last_day = getdate(valid_until) if valid_until else None
	classes = set(classes or [])

	def keep(trip):
		dep = get_datetime(trip["departure_datetime"])
		if dep < earliest or (last_day and getdate(dep) > last_day):
			return False
		return not classes or bool(classes & {c["travel_class"] for c in trip["classes"]})

	trips = []
	day_precision = get_currency_precision(result["trips"][0]["currency"]) if result["trips"] else 0
	for trip in result["trips"]:
		if not keep(trip):
			continue
		precision = get_currency_precision(trip["currency"])
		for c in trip["classes"]:
			c["price"] = _discounted(c["price"], percent, precision)
		trip["price_from"] = trip["classes"][0]["price"] if trip["classes"] else None
		trips.append(trip)
	for d in result["days"]:
		if getdate(d["date"]) < getdate(earliest) or (last_day and getdate(d["date"]) > last_day):
			d.update({"trips": 0, "price_from": None})
		elif d["price_from"] is not None:
			d["price_from"] = _discounted(d["price_from"], percent, day_precision)
	result.update(
		{
			"trips": trips,
			"from_city": from_city,
			"to_city": to_city,
			"earliest_departure": str(earliest),
			"valid_until": str(last_day) if last_day else None,
		}
	)
	return result


# --------------------------------------------------------------------------- agencies, policy, FAQ


def _hhmm(value) -> str | None:
	"""Time/timedelta/"H:MM:SS" -> zero-padded "HH:MM" (sortable, comparable as text)."""
	if value in (None, ""):
		return None
	parts = str(value).split(":")
	try:
		return f"{int(parts[0]) % 24:02d}:{int(parts[1]):02d}"
	except (ValueError, IndexError):
		return None


def list_agencies() -> list[dict]:
	branch = frappe.qb.DocType("Transport Branch")
	term = frappe.qb.DocType("Bus Terminal")
	rows = (
		frappe.qb.from_(branch)
		.join(term)
		.on(term.name == branch.terminal)
		.select(
			branch.name,
			branch.branch_name,
			Coalesce(branch.address, term.address).as_("address"),
			Coalesce(branch.telephone, term.telephone).as_("telephone"),
			term.terminal_name,
			term.city,
			term.region,
			term.latitude,
			term.longitude,
			term.opening_time,
			term.closing_time,
		)
		.where(branch.enabled == 1)
		.where(term.enabled == 1)
		.orderby(term.city)
		.orderby(branch.branch_name)
		.run(as_dict=True)
	)
	for r in rows:
		r["opening_time"] = _hhmm(r["opening_time"])
		r["closing_time"] = _hhmm(r["closing_time"])
		if r["latitude"] and r["longitude"]:
			r["map_url"] = (
				f"https://www.openstreetmap.org/?mlat={r['latitude']}&mlon={r['longitude']}#map=17/"
				f"{r['latitude']}/{r['longitude']}"
			)
		else:
			r["map_url"] = None
	return rows


def _num(value) -> float | int:
	value = flt(value)
	return int(value) if value == int(value) else round(value, 1)


def get_policy() -> dict:
	settings = frappe.get_cached_doc("Transport Settings")
	rules = sorted(
		(
			{"hours": _num(r.hours_before_departure), "percent": _num(r.refund_percent)}
			for r in settings.cancellation_policy
		),
		key=lambda r: -r["hours"],
	)
	return {
		"online": bool(cint(settings.allow_customer_cancellation)),
		"cutoff_hours": _num(settings.cancellation_cutoff_hours),
		"rules": rules,
		"hold_minutes": cint(settings.default_seat_hold_minutes) or 10,
		"payment_minutes": cint(settings.default_booking_expiry_minutes) or 30,
		"max_seats": cint(settings.max_seats_per_booking) or 10,
	}


def get_faq(lang: str) -> list[dict]:
	settings = frappe.get_cached_doc("Transport Settings")
	custom = [
		{"question": r.question, "answer": r.answer}
		for r in settings.website_faq or []
		if not r.language or r.language == lang
	]
	if custom:
		return custom
	policy = get_policy()
	return [
		{
			"question": _("How do I pay for my ticket?"),
			"answer": _(
				"Pay with MTN Mobile Money or Orange Money: you receive a prompt on your phone, approve it with your PIN and your e-tickets appear immediately. You can also reserve online and pay at any of our agencies before the payment deadline."
			),
		},
		{
			"question": _("Do I need to print my ticket?"),
			"answer": _(
				"No. Show the QR code on your phone at boarding. You can also print it or save it as a PDF from the My booking page."
			),
		},
		{
			"question": _("How long are my seats reserved?"),
			"answer": _(
				"Seats you select are held for {0} minutes while you enter passenger details. An unpaid booking is kept for {1} minutes, then the seats are released."
			).format(policy["hold_minutes"], policy["payment_minutes"]),
		},
		{
			"question": _("Can I cancel my trip?"),
			"answer": _(
				"Yes, from the My booking page, up to {0} hours before departure. The refund depends on how early you cancel; see the refund table on this page."
			).format(policy["cutoff_hours"]),
		},
		{
			"question": _("When should I arrive at the agency?"),
			"answer": _("Please arrive at least 30 minutes before departure with an identity document."),
		},
		{
			"question": _("How much luggage can I bring?"),
			"answer": _(
				"One suitcase in the hold and one small bag on board are included. Extra or oversized luggage is charged at the agency."
			),
		},
	]


# --------------------------------------------------------------------------- one booking (authorised by caller)


def _qr_data_uri(file_url: str | None) -> str | None:
	from ednix_transport.ticketing.verification import qr_data_uri

	return qr_data_uri(file_url)


def get_booking_details(booking_name: str) -> dict:
	"""Everything the 'My booking' page shows. The caller must have checked reference + phone."""
	from ednix_transport.booking.cancellation import CancellationNotAllowed, get_cancellation_quote
	from ednix_transport.payments.gateway import OPEN_STATUSES

	bk = frappe.get_doc("Transport Booking", booking_name)
	sched = frappe.get_doc("Transport Schedule", bk.schedule)
	tickets = frappe.get_all(
		"Transport Ticket",
		filters={"booking": bk.name},
		fields=[
			"name",
			"leg",
			"passenger_number",
			"passenger_name",
			"schedule",
			"seat_number",
			"ticket_status",
			"total_amount",
			"qr_code",
			"refund_percent",
			"return_valid_until",
			"travel_class",
		],
		order_by="leg asc, passenger_number asc, seat_number asc",
	)
	confirmed = bk.booking_status in ("Confirmed", "Partially Cancelled", "Completed")
	trips = {sched.name: _trip_info(sched)}
	for t in tickets:
		qr = t.pop("qr_code")
		t["leg"] = t.leg or "Outbound"
		t["qr"] = _qr_data_uri(qr) if confirmed and t.ticket_status == "Issued" else None
		if t.schedule and t.schedule not in trips:
			trips[t.schedule] = _trip_info(frappe.get_doc("Transport Schedule", t.schedule))
		t["trip"] = trips.get(t.schedule) if t.schedule else None
		t["valid_until"] = str(t.pop("return_valid_until") or "") or None

	open_tx = frappe.db.get_value(
		"Transport Payment Transaction",
		{"booking": bk.name, "payment_status": ["in", OPEN_STATUSES]},
		[
			"transaction_reference",
			"payment_method",
			"payment_status",
			"payer_phone",
			"checkout_url",
			"amount",
			"currency",
		],
		as_dict=True,
		order_by="creation desc",
	)
	refunds = frappe.get_all(
		"Transport Refund",
		filters={"booking": bk.name},
		fields=["name", "status", "refund_amount", "payout_method", "paid_at", "cancelled_at"],
		order_by="creation asc",
	)
	quote, cancel_reason = None, None
	if bk.booking_status in ("Pending Payment", "Confirmed", "Partially Cancelled"):
		try:
			quote = get_cancellation_quote(bk.name, cancelled_by="Customer")
		except CancellationNotAllowed as exc:
			cancel_reason = str(exc)
		except frappe.ValidationError as exc:
			cancel_reason = str(exc)
		frappe.clear_messages()

	deadline = get_datetime(bk.payment_deadline) if bk.payment_deadline else None
	return {
		"booking_reference": bk.name,
		"booking_status": bk.booking_status,
		"payment_status": bk.payment_status,
		"customer_name": bk.customer_name,
		"currency": bk.currency,
		"subtotal": bk.subtotal,
		"tax_amount": bk.tax_amount,
		"grand_total": bk.grand_total,
		"paid_amount": bk.paid_amount,
		"outstanding_amount": bk.outstanding_amount,
		"refunded_amount": bk.refunded_amount,
		"payment_deadline": str(deadline) if deadline else None,
		"can_pay": bk.booking_status == "Pending Payment"
		and flt(bk.outstanding_amount) > 0
		and (not deadline or deadline > now_datetime()),
		"open_payment": open_tx,
		"trip": trips[sched.name],
		"tickets": tickets,
		"round_trip": _round_trip_info(bk, tickets),
		"refunds": refunds,
		"cancellation": {"quote": quote, "not_allowed_reason": cancel_reason},
	}


def _trip_info(sched) -> dict:
	dep_term = frappe.get_cached_doc("Bus Terminal", sched.departure_terminal)
	dest_term = frappe.get_cached_doc("Bus Terminal", sched.destination_terminal)
	return {
		"schedule": sched.name,
		"from_city": dep_term.city,
		"from_terminal": dep_term.terminal_name,
		"from_address": dep_term.address,
		"to_city": dest_term.city,
		"to_terminal": dest_term.terminal_name,
		"departure_datetime": str(sched.departure_datetime),
		"estimated_arrival_datetime": str(sched.estimated_arrival_datetime),
		"travel_class": sched.travel_class,
		"status": sched.status,
		**bus_numbers(sched.bus),
	}


def bus_numbers(bus: str | None) -> dict:
	"""The bus's fleet number (painted on the coach) and its registration plate."""
	if not bus:
		return {"bus_code": "", "bus_plate": ""}
	plate = frappe.get_cached_value("Transport Bus", bus, "registration_number")
	return {"bus_code": bus, "bus_plate": plate or ""}


def _round_trip_info(bk, tickets) -> dict | None:
	"""The return part of a round trip and what the customer can still do with it."""
	if bk.journey_type != "Round Trip":
		return None
	from ednix_transport.booking import round_trip

	paid = bk.booking_status in ("Confirmed", "Partially Cancelled")
	changeable = {t.name for t in round_trip.changeable_return_tickets(bk.name)} if paid else set()
	returns = [t for t in tickets if t["leg"] == "Return"]
	open_count = sum(1 for t in returns if t["ticket_status"] == "Open")
	return {
		"return_mode": bk.return_mode,
		"from_city": bk.return_from_city,
		"to_city": bk.return_to_city,
		"valid_until": str(bk.return_valid_until) if bk.return_valid_until else None,
		"cutoff_hours": _num(round_trip.get_settings().cutoff_hours),
		"open_tickets": open_count,
		"changeable_tickets": sorted(changeable),
		"can_book": paid and bool(changeable) and open_count > 0,
		"can_change": paid and bool(changeable) and open_count == 0,
	}
