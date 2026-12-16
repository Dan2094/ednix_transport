"""Cancellation and refund endpoints.

Customers authorise with booking reference + phone (like ``track_booking``) and get
the refund set by the policy. Desk users need write access to the booking; only
managers may override the refund %, cancel a whole trip or mark a refund as paid.
"""

import json

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from ednix_transport.api.payments import _get_booking_for_customer, _ok
from ednix_transport.booking import cancellation

OVERRIDE_ROLES = (
	"System Manager",
	"Transport Administrator",
	"Transport Manager",
	"Booking Manager",
	"Transport Finance Manager",
)
TRIP_CANCEL_ROLES = ("System Manager", "Transport Administrator", "Transport Manager")
PAYOUT_ROLES = (
	"System Manager",
	"Transport Administrator",
	"Transport Finance Manager",
	"Transport Accountant",
)


def _ticket_list(tickets) -> list[str] | None:
	if tickets in (None, "", []):
		return None
	if isinstance(tickets, str):
		try:
			tickets = json.loads(tickets)
		except ValueError:
			tickets = [t.strip() for t in tickets.split(",")]
	if not isinstance(tickets, list):
		frappe.throw(_("tickets must be a list of ticket numbers."))
	return [str(t).strip() for t in tickets if str(t).strip()] or None


def _require_role(roles):
	if not set(roles) & set(frappe.get_roles()):
		frappe.throw(_("You are not allowed to do this."), frappe.PermissionError)


# ---------------------------------------------------------------- customer (guest)


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=20, seconds=60)
def get_cancellation_quote(booking_reference: str, customer_phone: str, tickets=None):
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	return _ok(cancellation.get_cancellation_quote(booking, _ticket_list(tickets), cancelled_by="Customer"))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=5, seconds=60)
def cancel_my_booking(booking_reference: str, customer_phone: str, tickets=None, reason: str | None = None):
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	# Reference + phone already authorised the customer. The engine creates credit notes and
	# refunds through ERPNext mappers that always check permissions, so run it as a system user.
	session_user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		result = cancellation.cancel_booking(
			booking, _ticket_list(tickets), reason=reason, cancelled_by="Customer"
		)
	finally:
		frappe.set_user(session_user)
	return _ok(result, _("Booking cancelled."))


# ---------------------------------------------------------------- desk


@frappe.whitelist(methods=["GET", "POST"])
def quote_cancellation(booking: str, tickets=None, refund_percent=None):
	frappe.has_permission("Transport Booking", "read", booking, throw=True)
	if refund_percent not in (None, ""):
		_require_role(OVERRIDE_ROLES)
	else:
		refund_percent = None
	return cancellation.get_cancellation_quote(
		booking, _ticket_list(tickets), cancelled_by="Agent", refund_percent=refund_percent
	)


@frappe.whitelist(methods=["POST"])
def cancel_booking(booking: str, tickets=None, reason: str | None = None, refund_percent=None):
	frappe.has_permission("Transport Booking", "write", booking, throw=True)
	if refund_percent not in (None, ""):
		_require_role(OVERRIDE_ROLES)
	else:
		refund_percent = None
	return cancellation.cancel_booking(
		booking, _ticket_list(tickets), reason=reason, cancelled_by="Agent", refund_percent=refund_percent
	)


@frappe.whitelist(methods=["POST"])
def cancel_trip(schedule: str, reason: str | None = None):
	frappe.has_permission("Transport Schedule", "write", schedule, throw=True)
	_require_role(TRIP_CANCEL_ROLES)
	return cancellation.cancel_schedule(schedule, reason)


@frappe.whitelist(methods=["POST"])
def mark_refund_paid(refund: str, payout_method: str, payout_reference: str, posting_date: str | None = None):
	frappe.has_permission("Transport Refund", "write", refund, throw=True)
	_require_role(PAYOUT_ROLES)
	return cancellation.mark_refund_paid(refund, payout_method, payout_reference, posting_date)


@frappe.whitelist(methods=["POST"])
def send_refund_with_saspay(refund: str, payout_method: str | None = None, phone: str | None = None):
	"""Pays a pending refund to the customer's MTN or Orange number from the SasPay wallet."""
	from ednix_transport.payments import payouts

	frappe.has_permission("Transport Refund", "write", refund, throw=True)
	_require_role(PAYOUT_ROLES)
	return payouts.send_refund(refund, payout_method, phone)


@frappe.whitelist(methods=["POST"])
def check_saspay_payout(refund: str):
	from ednix_transport.payments import payouts

	frappe.has_permission("Transport Refund", "read", refund, throw=True)
	return payouts.refresh_payout(refund)
