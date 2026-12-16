"""Mobile money endpoints.

Customer-facing endpoints authorise with booking reference + phone, like
``track_booking``. Provider callbacks authorise with the per-transaction secret in
the callback URL and never trust the request body.
"""

import re

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, get_datetime, now_datetime

from ednix_transport.payments import gateway

METHOD_ALIASES = {
	"mtn": "MTN Mobile Money",
	"mtn mobile money": "MTN Mobile Money",
	"momo": "MTN Mobile Money",
	"orange": "Orange Money",
	"orange money": "Orange Money",
	"om": "Orange Money",
}
STATUS_REFRESH_SECONDS = 10


def _ok(data, message="OK"):
	return {"success": True, "message": message, "data": data}


def _phone_variants(phone: str) -> list[str]:
	"""The ways the same Cameroonian number may have been typed when booking."""
	raw = (phone or "").strip()
	variants = {raw}
	digits = re.sub(r"\D", "", raw)
	digits = digits[2:] if digits.startswith("00") else digits
	digits = "237" + digits if len(digits) == 9 else digits
	if not re.fullmatch(r"2376\d{8}", digits):
		return [v for v in variants if v]
	intl, local = digits, digits[3:]
	variants.update({intl, f"+{intl}", local, f"+237 {local}", f"237 {local}", f"00{intl}"})
	return [v for v in variants if v]


def _get_booking_for_customer(booking_reference: str, customer_phone: str) -> str:
	if not (customer_phone or "").strip():
		frappe.throw(_("Phone number is required."), frappe.DoesNotExistError)
	name = frappe.db.get_value(
		"Transport Booking",
		{
			"name": (booking_reference or "").strip().upper(),
			"customer_phone": ["in", _phone_variants(customer_phone)],
		},
		"name",
	)
	if not name:
		frappe.throw(
			_("No booking found matching the supplied reference and phone number."), frappe.DoesNotExistError
		)
	return name


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def initiate_mobile_money_payment(
	booking_reference: str,
	customer_phone: str,
	payment_method: str,
	payer_phone: str | None = None,
	idempotency_key: str | None = None,
):
	"""Sends a payment prompt to the payer's phone for the booking's outstanding amount."""
	method = METHOD_ALIASES.get((payment_method or "").strip().lower(), payment_method)
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	result = gateway.initiate_payment(booking, method, payer_phone or customer_phone, idempotency_key)
	return _ok(result, _("Payment request sent. Approve it on your phone."))


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=60, seconds=60)
def get_payment_status(booking_reference: str, customer_phone: str, transaction_reference: str):
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	tx = frappe.db.get_value(
		"Transport Payment Transaction",
		{"transaction_reference": (transaction_reference or "").strip(), "booking": booking},
		["name", "payment_status", "status_checked_at", "needs_review"],
		as_dict=True,
	)
	if not tx:
		frappe.throw(_("Payment not found."), frappe.DoesNotExistError)

	if tx.payment_status in gateway.OPEN_STATUSES and (
		not tx.status_checked_at
		or get_datetime(tx.status_checked_at) < add_to_date(now_datetime(), seconds=-STATUS_REFRESH_SECONDS)
	):
		result = gateway.refresh_status(tx.name)
	elif (
		tx.payment_status == gateway.SUCCESSFUL
		and not tx.needs_review
		and frappe.db.get_value("Transport Booking", booking, "booking_status")
		not in gateway.CONFIRMED_STATES
	):
		# Paid but not confirmed yet (the webhook's job has not run): confirm the booking,
		# issue the tickets and post the invoice and payment entry now.
		result = gateway.refresh_status(tx.name)
	else:
		result = gateway.serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))

	bk = frappe.db.get_value("Transport Booking", booking, ["booking_status", "payment_status"], as_dict=True)
	result["booking_status"] = bk.booking_status
	result["booking_payment_status"] = bk.payment_status
	result["tickets"] = (
		frappe.get_all(
			"Transport Ticket",
			filters={"booking": booking},
			fields=["name", "passenger_name", "seat_number", "ticket_status"],
			order_by="seat_number asc",
		)
		if bk.booking_status == "Confirmed"
		else []
	)
	return _ok(result)


def _callback(payment_method: str):
	gateway.handle_callback(payment_method, frappe.form_dict.get("ref"), frappe.form_dict.get("token"))
	return {"status": "received"}


@frappe.whitelist(allow_guest=True, methods=["POST", "PUT"])
@rate_limit(limit=300, seconds=60)
def mtn_callback(**kwargs):
	return _callback("MTN Mobile Money")


@frappe.whitelist(allow_guest=True, methods=["POST", "PUT", "GET"])
@rate_limit(limit=300, seconds=60)
def orange_callback(**kwargs):
	return _callback("Orange Money")


# ---------------------------------------------------------------- desk actions


@frappe.whitelist(methods=["POST"])
def request_payment_for_booking(booking: str, payment_method: str, payer_phone: str):
	"""Desk: an agent sends a payment prompt to the customer's phone."""
	frappe.has_permission("Transport Booking", "write", booking, throw=True)
	frappe.has_permission("Transport Payment Transaction", "create", throw=True)
	return gateway.initiate_payment(booking, payment_method, payer_phone)


@frappe.whitelist(methods=["POST"])
def check_transaction_status(transaction: str):
	"""Desk: asks the provider for the latest status right now."""
	frappe.has_permission("Transport Payment Transaction", "read", transaction, throw=True)
	return gateway.refresh_status(transaction)


@frappe.whitelist(allow_guest=True, methods=["GET", "HEAD", "POST"])
@rate_limit(limit=600, seconds=60)
def saspay_webhook(**kwargs):
	"""SasPay webhook. Authorised by its HMAC signature on the raw body, never by the body.

	GET/HEAD answer OK so SasPay (or anyone) can check that the URL is reachable."""
	request = frappe.request
	if request and request.method != "POST":
		return {"status": "ok"}
	result = gateway.handle_saspay_webhook(
		request.get_data() if request else b"",
		request.headers.get("X-Webhook-Signature") if request else None,
		request.headers.get("X-Webhook-Timestamp") if request else None,
	)
	return result
