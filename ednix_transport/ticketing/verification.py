"""Ticket verification: what a scanned QR code opens.

The QR code on a ticket is a link to ``/travel/verify?t=<ticket>&k=<secret>``. Only the
SHA-256 hash of the secret is stored, so the page can tell a genuine ticket from a forged
one without the secret ever being kept in the database.

Anyone holding the ticket can open the page: it shows the trip and the ticket's state, and
the identity document number masked. Staff signed in to the desk see the full number and
can confirm boarding from the same page.
"""

import base64
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, formatdate, get_datetime, get_url, getdate, now_datetime

from ednix_transport.booking.seat_locking import verify_token

VERIFY_ROUTE = "/travel/verify"
DATE_FORMAT = "dd-MM-yyyy"
STAFF_ROLES = {
	"System Manager",
	"Transport Administrator",
	"Transport Manager",
	"Booking Manager",
	"Booking Agent",
	"Ticketing Officer",
}

# state -> can board
STATES = {
	"valid": True,
	"boarded": False,
	"cancelled": False,
	"expired": False,
	"open": False,
	"unpaid": False,
	"trip_closed": False,
	"invalid": False,
}


def verify_url(ticket_name: str, raw_token: str) -> str:
	return get_url(f"{VERIFY_ROUTE}?t={quote(ticket_name)}&k={quote(raw_token)}")


def is_staff(user: str | None = None) -> bool:
	user = user or frappe.session.user
	if user == "Guest":
		return False
	return bool(STAFF_ROLES.intersection(frappe.get_roles(user)))


def fmt_date(value) -> str:
	return formatdate(value, DATE_FORMAT) if value else ""


def fmt_datetime(value) -> str:
	if not value:
		return ""
	dt = get_datetime(value)
	return f"{fmt_date(dt)} {dt.strftime('%H:%M')}"


def mask_id(number: str | None) -> str:
	number = (number or "").strip()
	if not number:
		return ""
	if len(number) <= 4:
		return "•" * len(number)
	return "•" * (len(number) - 4) + number[-4:]


def _genuine(ticket_name: str, raw_token: str, by_number: bool = False):
	"""The ticket if ``raw_token`` is its secret. With ``by_number`` (staff typing a ticket number
	off a damaged ticket) the secret is not needed."""
	if not ticket_name or len(ticket_name) > 140 or len(raw_token or "") > 200:
		return None
	if not raw_token and not by_number:
		return None
	ticket = frappe.db.get_value(
		"Transport Ticket",
		ticket_name,
		[
			"name",
			"ticket_token_hash",
			"ticket_status",
			"boarding_status",
			"payment_status",
			"booking",
			"leg",
			"passenger_number",
			"passenger_name",
			"schedule",
			"seat_number",
			"travel_class",
			"currency",
			"total_amount",
			"issued_at",
			"boarded_at",
			"return_from_city",
			"return_to_city",
			"return_valid_until",
		],
		as_dict=True,
	)
	if not ticket:
		return None
	if by_number and not raw_token:
		return ticket
	if not ticket.ticket_token_hash or not verify_token(raw_token, ticket.ticket_token_hash):
		return None
	return ticket


def _state(ticket, sched) -> tuple[str, str]:
	"""(state, message) for a genuine ticket."""
	if ticket.ticket_status == "Cancelled":
		return "cancelled", _("This ticket has been cancelled.")
	if ticket.ticket_status == "Expired":
		return "expired", _("This ticket has expired.")
	if ticket.ticket_status == "Open":
		return "open", _("Open return: no trip has been booked on this ticket yet.")
	if ticket.ticket_status == "Boarded" or ticket.boarding_status == "Boarded":
		return "boarded", _("Already used: the passenger boarded on {0}.").format(
			fmt_datetime(ticket.boarded_at)
		)
	if ticket.payment_status not in ("Paid",):
		return "unpaid", _("This ticket is not paid.")
	if sched and sched.status in ("Cancelled", "Completed", "Departed"):
		return "trip_closed", _("The trip is {0}: this ticket can no longer be used.").format(
			_(sched.status).lower()
		)
	return "valid", _("The passenger can board.")


def qr_data_uri(file_url: str | None) -> str | None:
	if not file_url:
		return None
	name = frappe.db.get_value("File", {"file_url": file_url}, "name")
	if not name:
		return None
	try:
		content = frappe.get_doc("File", name).get_content()
	except Exception:
		return None
	if isinstance(content, str):
		content = content.encode()
	return "data:image/png;base64," + base64.b64encode(content).decode()


def ticket_details(ticket_name: str, raw_token: str, staff: bool | None = None) -> dict:
	"""Everything the verification page shows. Never throws: a bad link gives state 'invalid'.

	Staff may look a ticket up by its number alone (no QR secret); the page then says so, so
	the agent checks the passenger's identity document before boarding."""
	staff = is_staff() if staff is None else staff
	by_number = bool(staff and not raw_token)
	ticket = _genuine(ticket_name, raw_token, by_number=by_number)
	if not ticket:
		message = _("No ticket with this number.") if by_number else _("This QR code is not a valid ticket.")
		return {"state": "invalid", "can_board": False, "message": message, "staff": staff}

	sched = frappe.get_doc("Transport Schedule", ticket.schedule) if ticket.schedule else None
	state, message = _state(ticket, sched)
	booking = frappe.db.get_value(
		"Transport Booking",
		ticket.booking,
		["name", "customer_name", "journey_type", "booking_status"],
		as_dict=True,
	)
	pax = (
		frappe.db.get_value(
			"Booking Passenger",
			{"parent": ticket.booking, "passenger_number": ticket.passenger_number},
			["identification_type", "identification_number", "telephone"],
			as_dict=True,
		)
		or frappe._dict()
	)

	trip = None
	if sched:
		dep = frappe.get_cached_doc("Bus Terminal", sched.departure_terminal)
		arr = frappe.get_cached_doc("Bus Terminal", sched.destination_terminal)
		trip = {
			"schedule": sched.name,
			"from_city": dep.city,
			"from_terminal": dep.terminal_name,
			"to_city": arr.city,
			"to_terminal": arr.terminal_name,
			"departure_date": fmt_date(sched.departure_datetime),
			"departure_time": get_datetime(sched.departure_datetime).strftime("%H:%M"),
			"arrival_date": fmt_date(sched.estimated_arrival_datetime),
			"arrival_time": get_datetime(sched.estimated_arrival_datetime).strftime("%H:%M"),
			"bus": frappe.db.get_value("Transport Bus", sched.bus, "registration_number") or sched.bus,
			"status": sched.status,
			"is_vip": cint(sched.get("is_vip")),
			"is_today": getdate(sched.departure_datetime) == getdate(now_datetime()),
		}

	return {
		"state": state,
		"can_board": STATES[state] and staff,
		"message": message,
		"staff": staff,
		"by_number": by_number,
		"ticket": ticket.name,
		"booking": ticket.booking,
		"leg": ticket.leg or "Outbound",
		"round_trip": (booking or {}).get("journey_type") == "Round Trip",
		"passenger_name": ticket.passenger_name,
		"id_type": pax.get("identification_type") or "",
		"id_number": (pax.get("identification_number") or "")
		if staff
		else mask_id(pax.get("identification_number")),
		"telephone": pax.get("telephone") if staff else "",
		"seat_number": ticket.seat_number,
		"travel_class": ticket.travel_class,
		"currency": ticket.currency,
		"total_amount": ticket.total_amount,
		"payment_status": ticket.payment_status,
		"ticket_status": ticket.ticket_status,
		"issued_at": fmt_datetime(ticket.issued_at),
		"boarded_at": fmt_datetime(ticket.boarded_at),
		"return_from_city": ticket.return_from_city,
		"return_to_city": ticket.return_to_city,
		"valid_until": fmt_date(ticket.return_valid_until),
		"trip": trip,
	}


def board(ticket_name: str, raw_token: str) -> dict:
	"""Staff confirm that the passenger has boarded. Idempotent for a ticket already boarded."""
	if not is_staff():
		raise frappe.PermissionError(_("Only transport staff can confirm boarding."))
	details = ticket_details(ticket_name, raw_token, staff=True)
	if details["state"] == "boarded":
		return details
	if not details["can_board"]:
		frappe.throw(details["message"], title=_("Cannot board"))

	# Lock the row so two scanners cannot board the same ticket twice.
	frappe.db.sql("SELECT name FROM `tabTransport Ticket` WHERE name = %s FOR UPDATE", ticket_name)
	if frappe.db.get_value("Transport Ticket", ticket_name, "boarding_status") != "Boarded":
		now = now_datetime()
		frappe.db.set_value(
			"Transport Ticket",
			ticket_name,
			{
				"ticket_status": "Boarded",
				"boarding_status": "Boarded",
				"boarded_at": now,
				"validated_at": now,
			},
		)
		frappe.get_doc("Transport Ticket", ticket_name).add_comment(
			"Info", _("Boarding confirmed by {0} from the QR verification page.").format(frappe.session.user)
		)
	return ticket_details(ticket_name, raw_token, staff=True)
