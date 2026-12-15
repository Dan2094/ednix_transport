import io
import secrets

import frappe
from frappe import _
from frappe.utils import now_datetime

from ednix_transport.booking.seat_locking import hash_token, verify_token

QR_PREFIX = "EDNIX-TKT"


def generate_qr_image_bytes(payload: str) -> bytes:
	import qrcode

	qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
	qr.add_data(payload)
	qr.make(fit=True)
	img = qr.make_image(fill_color="black", back_color="white")
	buf = io.BytesIO()
	img.save(buf, format="PNG")
	return buf.getvalue()


def build_qr_payload(ticket_name: str, raw_token: str) -> str:
	"""The QR code is a link: scanning it opens the ticket's verification page."""
	from ednix_transport.ticketing.verification import verify_url

	return verify_url(ticket_name, raw_token)


def parse_qr_payload(payload: str) -> tuple[str, str]:
	"""(ticket, secret) from a scanned code: the verification link, or the older
	``EDNIX-TKT:<ticket>:<secret>`` text printed on tickets issued before it."""
	from urllib.parse import parse_qs, urlsplit

	payload = (payload or "").strip()
	if payload.startswith(("http://", "https://")):
		query = parse_qs(urlsplit(payload).query)
		ticket, token = (query.get("t") or [""])[0], (query.get("k") or [""])[0]
		if ticket and token:
			return ticket, token
		frappe.throw(_("Invalid ticket QR code."))
	parts = payload.split(":")
	if len(parts) != 3 or parts[0] != QR_PREFIX:
		frappe.throw(_("Invalid ticket QR code."))
	return parts[1], parts[2]


def verify_ticket_qr(payload: str) -> str:
	"""Returns the ticket name if the QR payload is genuine, otherwise throws."""
	ticket_name, raw_token = parse_qr_payload(payload)
	ticket = frappe.db.get_value(
		"Transport Ticket", ticket_name, ["ticket_token_hash", "ticket_status"], as_dict=True
	)
	if not ticket or not ticket.ticket_token_hash or not verify_token(raw_token, ticket.ticket_token_hash):
		frappe.throw(_("Invalid ticket QR code."))
	if ticket.ticket_status == "Cancelled":
		frappe.throw(_("Ticket {0} has been cancelled.").format(ticket_name))
	if ticket.ticket_status == "Open":
		frappe.throw(
			_("Ticket {0} is an open return: no trip has been booked on it yet.").format(ticket_name)
		)
	if ticket.ticket_status == "Expired":
		frappe.throw(_("Ticket {0} has expired.").format(ticket_name))
	return ticket_name


def _attach_qr(ticket, raw_token: str) -> str:
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{ticket.name}_qr.png",
			"attached_to_doctype": "Transport Ticket",
			"attached_to_name": ticket.name,
			"attached_to_field": "qr_code",
			"is_private": 1,
			"content": generate_qr_image_bytes(build_qr_payload(ticket.name, raw_token)),
		}
	)
	file_doc.save(ignore_permissions=True)
	return file_doc.file_url


def issue_tickets_for_booking(booking_doc) -> list:
	"""Creates one Transport Ticket per passenger and per leg (idempotent).

	Round trips also get a return ticket per passenger: on its trip and seat for a dated return,
	or ``Open`` (no trip yet) for an open return. Returns outbound tickets first, then returns.

	The QR code carries a random token; only its SHA-256 hash is stored on the ticket.
	"""
	if isinstance(booking_doc, str):
		booking_doc = frappe.get_doc("Transport Booking", booking_doc)

	sched = frappe.get_doc("Transport Schedule", booking_doc.schedule)
	seat_lookup = {s.passenger_number: s for s in booking_doc.seats}
	issued_tickets = []
	now = now_datetime()

	for pax in booking_doc.passengers:
		if pax.ticket and frappe.db.exists("Transport Ticket", pax.ticket):
			issued_tickets.append(frappe.get_doc("Transport Ticket", pax.ticket))
			continue

		seat_row = seat_lookup.get(pax.passenger_number)
		if not seat_row:
			frappe.throw(
				_("Missing seat allocation for passenger #{0} ({1}).").format(
					pax.passenger_number, pax.full_name
				)
			)

		raw_qr_token = secrets.token_urlsafe(32)
		ticket = frappe.new_doc("Transport Ticket")
		ticket.company = booking_doc.company
		ticket.booking = booking_doc.name
		ticket.passenger_name = pax.full_name
		ticket.customer = booking_doc.customer
		ticket.leg = "Outbound"
		ticket.passenger_number = pax.passenger_number
		ticket.travel_class = pax.travel_class
		ticket.schedule = booking_doc.schedule
		ticket.route = sched.route
		ticket.seat_number = seat_row.seat_number
		ticket.ticket_token_hash = hash_token(raw_qr_token)
		ticket.fare = seat_row.fare
		ticket.discount = seat_row.discount
		ticket.tax_amount = seat_row.tax_amount
		ticket.total_amount = seat_row.total_amount
		ticket.currency = booking_doc.currency
		ticket.payment_status = booking_doc.payment_status
		ticket.ticket_status = "Issued"
		ticket.boarding_status = "Not Boarded"
		ticket.issued_at = now
		ticket.insert(ignore_permissions=True)

		ticket.db_set("qr_code", _attach_qr(ticket, raw_qr_token), update_modified=False)
		pax.db_set("ticket", ticket.name, update_modified=False)
		issued_tickets.append(ticket)

	issued_tickets += _issue_return_tickets(booking_doc, now)
	return issued_tickets


def _issue_return_tickets(booking_doc, now) -> list:
	tickets = []
	pax_by_number = {p.passenger_number: p for p in booking_doc.passengers}
	for leg in booking_doc.get("return_legs") or []:
		if leg.ticket and frappe.db.exists("Transport Ticket", leg.ticket):
			tickets.append(frappe.get_doc("Transport Ticket", leg.ticket))
			continue
		if leg.status == "Cancelled":
			continue
		pax = pax_by_number[leg.passenger_number]
		dated = bool(leg.schedule)
		raw_qr_token = secrets.token_urlsafe(32)
		ticket = frappe.new_doc("Transport Ticket")
		ticket.company = booking_doc.company
		ticket.booking = booking_doc.name
		ticket.leg = "Return"
		ticket.passenger_number = leg.passenger_number
		ticket.passenger_name = pax.full_name
		ticket.travel_class = leg.travel_class
		ticket.customer = booking_doc.customer
		if dated:
			ticket.schedule = leg.schedule
			ticket.route = frappe.db.get_value("Transport Schedule", leg.schedule, "route")
			ticket.seat_number = leg.seat_number
		ticket.return_from_city = booking_doc.return_from_city
		ticket.return_to_city = booking_doc.return_to_city
		ticket.return_valid_until = booking_doc.return_valid_until
		ticket.reference_fare = leg.reference_fare
		ticket.ticket_token_hash = hash_token(raw_qr_token)
		ticket.fare = leg.fare
		ticket.discount = leg.discount
		ticket.tax_amount = leg.tax_amount
		ticket.total_amount = leg.total_amount
		ticket.currency = booking_doc.currency
		ticket.payment_status = booking_doc.payment_status
		# The QR is issued now and becomes valid once a trip is booked on the ticket.
		ticket.ticket_status = "Issued" if dated else "Open"
		ticket.boarding_status = "Not Boarded"
		ticket.issued_at = now
		ticket.insert(ignore_permissions=True)

		ticket.db_set("qr_code", _attach_qr(ticket, raw_qr_token), update_modified=False)
		leg.db_set("ticket", ticket.name, update_modified=False)
		tickets.append(ticket)
	return tickets
