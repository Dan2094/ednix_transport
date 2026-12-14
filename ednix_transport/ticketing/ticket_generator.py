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
	return f"{QR_PREFIX}:{ticket_name}:{raw_token}"


def parse_qr_payload(payload: str) -> tuple[str, str]:
	parts = (payload or "").strip().split(":")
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
	"""Creates one Transport Ticket per passenger (idempotent).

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

	return issued_tickets
