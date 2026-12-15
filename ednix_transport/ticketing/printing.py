"""Data for the desk print formats (available in Jinja, see hooks.jinja).

- "Ednix Boarding Pass" on Transport Ticket: the ticket in the same layout as the website.
- "Ednix Trip Manifest" on Transport Schedule: the crew and the passengers of one trip,
  with their identity documents, for the driver and the road checks.
"""

import frappe
from frappe import _
from frappe.utils import cint, get_datetime

from ednix_transport.ticketing.verification import fmt_date, fmt_datetime, qr_data_uri
from ednix_transport.website.data import bus_numbers

LIVE_TICKETS = ("Issued", "Validated", "Boarded")


def _brand_name(company: str | None = None) -> str:
	settings = frappe.get_cached_doc("Transport Settings")
	if settings.website_title:
		return settings.website_title
	tc = settings.default_transport_company or frappe.db.get_value(
		"Transport Company", {"enabled": 1}, "name"
	)
	if tc:
		return frappe.db.get_value("Transport Company", tc, "company_name") or tc
	return company or ""


def _terminal(name: str | None) -> frappe._dict:
	if not name:
		return frappe._dict()
	return frappe.get_cached_doc("Bus Terminal", name)


def _time(value) -> str:
	return get_datetime(value).strftime("%H:%M") if value else ""


def ticket_pass(ticket_name: str) -> dict:
	"""Everything the boarding pass print shows for one ticket."""
	tk = frappe.get_doc("Transport Ticket", ticket_name)
	tk.check_permission("print")
	booking = (
		frappe.db.get_value("Transport Booking", tk.booking, ["journey_type", "customer_name"], as_dict=True)
		or frappe._dict()
	)
	pax = (
		frappe.db.get_value(
			"Booking Passenger",
			{"parent": tk.booking, "passenger_number": tk.passenger_number},
			["identification_type", "identification_number"],
			as_dict=True,
		)
		or frappe._dict()
	)
	sched = frappe.get_doc("Transport Schedule", tk.schedule) if tk.schedule else None
	dep = _terminal(sched.departure_terminal if sched else None)
	arr = _terminal(sched.destination_terminal if sched else None)
	round_trip = booking.journey_type == "Round Trip"
	leg = tk.leg or "Outbound"
	return {
		"brand": _brand_name(tk.company),
		"name": tk.name,
		"booking": tk.booking,
		"passenger_name": tk.passenger_name,
		"id_type": _(pax.identification_type) if pax.identification_type else "",
		"id_number": pax.identification_number or "",
		"seat": tk.seat_number or "—",
		"travel_class": tk.travel_class or "",
		"price": frappe.utils.fmt_money(tk.total_amount, 0, tk.currency),
		"kind": f"{_('Round trip')} · {_('Return') if leg == 'Return' else _('Outbound')}"
		if round_trip
		else _("One way"),
		"status": {
			"Issued": _("Valid"),
			"Open": _("Open return"),
			"Boarded": _("Boarded"),
			"Validated": _("Validated"),
			"Cancelled": _("Cancelled"),
			"Expired": _("Expired"),
		}.get(tk.ticket_status, _(tk.ticket_status)),
		"valid": fmt_date(sched.departure_datetime) if sched else fmt_date(tk.return_valid_until),
		"from_city": dep.get("city") or tk.return_from_city or "",
		"from_terminal": dep.get("terminal_name") or "",
		"to_city": arr.get("city") or tk.return_to_city or "",
		"to_terminal": arr.get("terminal_name") or "",
		"departure": _time(sched.departure_datetime) if sched else "",
		"arrival": _time(sched.estimated_arrival_datetime) if sched else "",
		"qr": qr_data_uri(tk.qr_code) if tk.ticket_status in LIVE_TICKETS else None,
		**bus_numbers(sched.bus if sched else None),
	}


def _crew_row(role: str, doctype: str, name: str | None) -> dict | None:
	if not name:
		return None
	fields = ["full_name", "telephone", "identification_type", "identification_number"]
	if doctype == "Transport Driver":
		fields += ["driving_license_number", "license_category", "license_expiry"]
	person = frappe.db.get_value(doctype, name, fields, as_dict=True) or frappe._dict()
	return {
		"role": role,
		"code": name,
		"full_name": person.full_name or name,
		"telephone": person.telephone or "",
		"id_type": _(person.identification_type) if person.identification_type else "",
		"id_number": person.identification_number or "",
		"license": " ".join(
			filter(None, [person.get("driving_license_number"), person.get("license_category")])
		),
		"license_expiry": fmt_date(person.get("license_expiry")),
	}


def trip_manifest(schedule_name: str) -> dict:
	"""Crew and passengers of one trip, with identity documents."""
	sched = frappe.get_doc("Transport Schedule", schedule_name)
	sched.check_permission("print")
	dep = _terminal(sched.departure_terminal)
	arr = _terminal(sched.destination_terminal)
	bus = (
		frappe.db.get_value(
			"Transport Bus", sched.bus, ["registration_number", "bus_type", "capacity"], as_dict=True
		)
		or frappe._dict()
	)

	crew = [
		_crew_row(_("Driver"), "Transport Driver", sched.driver),
		_crew_row(_("Assistant driver"), "Transport Driver", sched.assistant),
	]
	if cint(sched.get("is_vip")):
		crew.append(_crew_row(_("Hostess"), "Transport Hostess", sched.get("hostess")))

	# Every live ticket on this trip: outbound passengers and returns booked onto it.
	tickets = frappe.db.sql(
		"""
		SELECT t.name, t.booking, t.leg, t.seat_number, t.passenger_name, t.travel_class,
			t.ticket_status, t.boarding_status, t.payment_status,
			p.identification_type, p.identification_number, p.telephone
		FROM `tabTransport Ticket` t
		LEFT JOIN `tabBooking Passenger` p
			ON p.parent = t.booking AND p.parenttype = 'Transport Booking'
			AND p.passenger_number = t.passenger_number
		WHERE t.schedule = %s AND t.ticket_status IN %s
		""",
		(schedule_name, LIVE_TICKETS),
		as_dict=True,
	)

	def seat_key(row):
		seat = row.seat_number or ""
		digits = "".join(ch for ch in seat if ch.isdigit())
		return (int(digits) if digits else 9999, seat)

	passengers = []
	for i, row in enumerate(sorted(tickets, key=seat_key), start=1):
		passengers.append(
			{
				"no": i,
				"seat": row.seat_number or "",
				"name": row.passenger_name,
				"id_type": _(row.identification_type) if row.identification_type else "",
				"id_number": row.identification_number or "",
				"telephone": row.telephone or "",
				"ticket": row.name,
				"booking": row.booking,
				"leg": _("Return") if row.leg == "Return" else _("Outbound"),
				"travel_class": row.travel_class or "",
				"boarded": row.boarding_status == "Boarded",
				"paid": row.payment_status == "Paid",
			}
		)

	return {
		"brand": _brand_name(sched.company),
		"schedule": sched.name,
		"status": _(sched.status),
		"from_city": dep.get("city") or "",
		"from_terminal": dep.get("terminal_name") or "",
		"to_city": arr.get("city") or "",
		"to_terminal": arr.get("terminal_name") or "",
		"departure": fmt_datetime(sched.departure_datetime),
		"arrival": fmt_datetime(sched.estimated_arrival_datetime),
		"bus": bus.registration_number or sched.bus,
		"bus_type": bus.bus_type or "",
		"capacity": cint(bus.capacity or sched.total_capacity),
		"travel_class": sched.travel_class,
		"is_vip": cint(sched.get("is_vip")),
		"crew": [c for c in crew if c],
		"passengers": passengers,
		"boarded": sum(1 for p in passengers if p["boarded"]),
		"missing_id": sum(1 for p in passengers if not p["id_number"]),
		"printed_at": fmt_datetime(frappe.utils.now_datetime()),
		"printed_by": frappe.utils.get_fullname(frappe.session.user),
	}


# Names used in the print format templates (Jinja exposes a function under its own name).
def ednix_ticket_pass(ticket_name: str) -> dict:
	return ticket_pass(ticket_name)


def ednix_trip_manifest(schedule_name: str) -> dict:
	return trip_manifest(schedule_name)
