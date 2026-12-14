"""Counter operations for agency staff: taking payment for an online reservation."""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from ednix_transport.booking.fare_engine import get_currency_precision
from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting

COUNTER_METHODS = ("Agency Cash", "Bank Transfer", "Bank Card")
COUNTER_ROLES = (
	"System Manager",
	"Transport Administrator",
	"Transport Manager",
	"Booking Manager",
	"Booking Agent",
	"Ticketing Officer",
	"Transport Finance Manager",
	"Transport Accountant",
)


@frappe.whitelist(methods=["POST"])
def record_agency_payment(booking: str, payment_method: str = "Agency Cash", reference: str | None = None):
	"""Records a payment taken at the counter and confirms the booking (tickets, invoice, payment).

	For a customer who reserved online and pays at an agency. The full outstanding amount is
	taken; the money goes to the branch's cash account (or the bank account for transfers/cards).
	"""
	if not set(COUNTER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("You are not allowed to take payments."), frappe.PermissionError)
	frappe.has_permission("Transport Booking", "write", booking, throw=True)
	if payment_method not in COUNTER_METHODS:
		frappe.throw(_("Payment method must be one of: {0}.").format(", ".join(COUNTER_METHODS)))

	bk = frappe.get_doc("Transport Booking", booking)
	if bk.booking_status != "Pending Payment" or bk.payment_status == "Paid":
		frappe.throw(_("Booking {0} is not awaiting payment.").format(bk.name))
	precision = get_currency_precision(bk.currency)
	amount = flt(bk.outstanding_amount or bk.grand_total, precision)
	if amount <= 0:
		frappe.throw(_("Booking {0} has nothing left to pay.").format(bk.name))

	suffix = frappe.generate_hash(length=8).upper()
	tx = frappe.new_doc("Transport Payment Transaction")
	tx.company = bk.company
	tx.booking = bk.name
	tx.customer = bk.customer
	tx.transaction_reference = f"AGY-{bk.name}-{suffix}"
	tx.provider_transaction_id = (reference or "").strip() or f"COUNTER-{suffix}"
	tx.idempotency_key = f"counter-{bk.name}-{suffix}"
	tx.payment_method = payment_method
	tx.amount = amount
	tx.currency = bk.currency
	tx.initiated_at = now_datetime()
	tx.verified_at = now_datetime()
	tx.payment_status = "Successful"
	tx.insert(ignore_permissions=True)

	result = confirm_booking_and_post_accounting(bk.name, payment_transaction_name=tx.name)
	return {"transaction": tx.name, "amount": amount, "currency": bk.currency, "result": result}
