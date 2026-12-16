"""Refund payouts through SasPay.

A pending Transport Refund can be sent to the customer's MTN or Orange number from
the SasPay wallet. The rules mirror collections:

* The idempotency key is saved *before* the call that moves money and reused for
  every retry of the same attempt, so a timeout can never pay twice.
* The status is only ever taken from SasPay's verify endpoint (webhooks just trigger
  the check). When SasPay confirms, the refund is recorded with ``mark_refund_paid``,
  posting the Payment Entry from the SasPay clearing account.
* A failed payout clears the key: the next attempt is a new payout.
"""

import uuid

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime

from ednix_transport.payments.providers import ProviderError, get_saspay, get_settings
from ednix_transport.payments.providers.base import FAILED, PENDING, SUCCESSFUL

PAYOUT_METHODS = ("MTN Mobile Money", "Orange Money")


def send_refund(refund_name: str, payout_method: str | None = None, phone: str | None = None) -> dict:
	settings = get_settings()
	if not cint(settings.get("enable_saspay")) or not cint(settings.get("saspay_refund_payouts")):
		frappe.throw(_("Refund payouts through SasPay are not enabled in Mobile Money Settings."))
	provider = get_saspay(settings)

	refund = frappe.get_doc("Transport Refund", refund_name, for_update=True)
	if refund.status != "Pending":
		frappe.throw(_("Refund {0} is {1}; nothing to pay.").format(refund.name, refund.status))
	if refund.saspay_payout_status == "Pending" and refund.saspay_payout_id:
		frappe.throw(_("A SasPay payout is already in progress for this refund."))
	payout_method = payout_method or refund.payout_method
	if payout_method not in PAYOUT_METHODS:
		frappe.throw(_("SasPay can pay refunds to MTN Mobile Money or Orange Money only."))
	phone = (phone or refund.payout_phone or refund.customer_phone or "").strip()
	if not phone:
		frappe.throw(_("Enter the number to pay the refund to."))

	# A key left from an attempt whose answer never came (timeout) is reused: if that
	# payout did go through, SasPay returns it instead of paying a second time.
	key = refund.saspay_payout_key if refund.saspay_payout_status == "Pending" else None
	key = key or f"{refund.name}-{uuid.uuid4().hex[:12]}"
	refund.db_set(
		{
			"payout_method": payout_method,
			"payout_phone": phone,
			"saspay_payout_key": key,
			"saspay_payout_status": PENDING,
			"saspay_payout_id": None,
			"saspay_payout_requested_at": now_datetime(),
			"saspay_payout_message": None,
		}
	)
	frappe.db.commit()

	try:
		data = provider.initiate_payout(
			amount=refund.refund_amount,
			currency=refund.currency,
			payout_method=payout_method,
			phone=phone,
			name=refund.customer_name,
			description=f"Refund {refund.name} ({refund.booking})",
			key=key,
		)
	except ProviderError as exc:
		frappe.db.rollback()
		if exc.retryable:
			message = _("No answer from SasPay yet ({0}). Send again: the same payout is reused.").format(exc)
			values = {"saspay_payout_message": message[:1000]}
		else:
			message = str(exc)
			values = {
				"saspay_payout_status": FAILED,
				"saspay_payout_key": None,
				"saspay_payout_message": message[:1000],
			}
		frappe.db.set_value("Transport Refund", refund.name, values)
		frappe.db.commit()
		frappe.log_error(title="SasPay payout error", message=f"{refund.name}: {exc}\n{exc.response or ''}")
		frappe.throw(message, title=_("SasPay payout"))

	frappe.db.set_value(
		"Transport Refund",
		refund.name,
		{
			"saspay_payout_id": str(data["id"]),
			"saspay_payout_message": (data.get("message") or "")[:1000],
		},
	)
	frappe.db.commit()
	return refresh_payout(refund.name)


def refresh_payout(refund_name: str) -> dict:
	"""Asks SasPay for the payout's status; records the refund as paid on success (idempotent)."""
	refund = frappe.db.get_value(
		"Transport Refund",
		refund_name,
		["name", "status", "saspay_payout_id", "saspay_payout_status", "payout_method", "refund_amount"],
		as_dict=True,
	)
	if not refund or not refund.saspay_payout_id or refund.saspay_payout_status != PENDING:
		return _summary(refund_name)

	try:
		result = get_saspay().get_payout_status(refund.saspay_payout_id)
	except ProviderError as exc:
		frappe.db.set_value("Transport Refund", refund.name, "saspay_payout_checked_at", now_datetime())
		frappe.db.commit()
		if not exc.retryable:
			frappe.log_error(title="SasPay payout check failed", message=f"{refund.name}: {exc}")
		return _summary(refund.name)

	frappe.db.set_value(
		"Transport Refund",
		refund.name,
		{"saspay_payout_checked_at": now_datetime(), "saspay_payout_message": result.message[:1000]},
	)
	if result.status == PENDING:
		frappe.db.commit()
		return _summary(refund.name)
	if result.status == FAILED:
		frappe.db.set_value(
			"Transport Refund",
			refund.name,
			{"saspay_payout_status": FAILED, "saspay_payout_key": None},
		)
		frappe.get_doc("Transport Refund", refund.name).add_comment(
			"Comment", _("SasPay payout {0} failed ({1}).").format(refund.saspay_payout_id, result.message)
		)
		frappe.db.commit()
		return _summary(refund.name)

	# SUCCESS: record it once.
	frappe.db.set_value("Transport Refund", refund.name, "saspay_payout_status", SUCCESSFUL)
	frappe.db.commit()
	if refund.status == "Pending":
		from ednix_transport.booking.cancellation import mark_refund_paid

		try:
			mark_refund_paid(
				refund.name,
				refund.payout_method,
				str(result.provider_transaction_id or refund.saspay_payout_id),
				gateway="SasPay",
			)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="SasPay payout paid but not recorded",
				message=f"{refund.name}\n{frappe.get_traceback()}",
			)
			frappe.get_doc("Transport Refund", refund.name).add_comment(
				"Comment",
				_("SasPay paid this refund but the payment could not be posted. Use Mark as Paid."),
			)
			frappe.db.commit()
	return _summary(refund.name)


def poll_pending_payouts() -> int:
	"""Scheduler: webhooks get lost, so pending payouts are also checked by polling."""
	names = frappe.get_all(
		"Transport Refund",
		filters={
			"saspay_payout_status": PENDING,
			"saspay_payout_id": ["is", "set"],
			"saspay_payout_checked_at": ["<", add_to_date(now_datetime(), seconds=-50)],
		},
		pluck="name",
		limit=50,
	) + frappe.get_all(
		"Transport Refund",
		filters={
			"saspay_payout_status": PENDING,
			"saspay_payout_id": ["is", "set"],
			"saspay_payout_checked_at": ["is", "not set"],
		},
		pluck="name",
		limit=50,
	)
	for name in names:
		try:
			refresh_payout(name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="SasPay payout polling error", message=f"{name}\n{frappe.get_traceback()}")
	return len(names)


def _summary(refund_name: str) -> dict:
	values = frappe.db.get_value(
		"Transport Refund",
		refund_name,
		[
			"name",
			"status",
			"saspay_payout_status",
			"saspay_payout_id",
			"saspay_payout_message",
			"payment_entry",
		],
		as_dict=True,
	)
	return dict(values or {})
