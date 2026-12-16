"""Mobile money payment orchestration (MTN MoMo, Orange Money, directly or through SasPay).

Rules this module follows:

* A callback is only a hint. Its body is never trusted: the callback URL carries a
  per-transaction secret (only its hash is stored), and on a valid callback the
  status is fetched from the provider's API before anything is recorded.
* The provider reference is saved *before* the call that asks the customer to pay,
  so a timeout can never lose a payment: the transaction stays Pending and the
  poller asks the provider what happened.
* No database lock is held during an HTTP call. Recording a verified status takes
  the same schedule -> booking locks as booking confirmation, so callbacks, polling
  and manual checks are serialised and idempotent.
* A SasPay webhook is handled the same way: its HMAC signature and age are checked,
  then the status is fetched from SasPay's verify endpoint.
* If money arrives but the booking cannot be confirmed (seat taken after expiry,
  amount mismatch), the transaction is flagged ``needs_review`` for a refund or a
  manual confirmation instead of failing silently.
"""

import json
import secrets
import uuid

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from ednix_transport.booking.seat_locking import hash_token, verify_token
from ednix_transport.payments.phone import normalize_cm_msisdn
from ednix_transport.payments.providers import (
	DIRECT,
	SASPAY,
	ProviderError,
	gateway_for,
	get_provider,
	get_settings,
	site_origin,
)
from ednix_transport.payments.providers.base import EXPIRED, FAILED, PENDING, SUCCESSFUL, StatusResult

MOBILE_MONEY_METHODS = ("MTN Mobile Money", "Orange Money")
OPEN_STATUSES = ("Initiated", PENDING)
CALLBACK_ENDPOINTS = {
	"MTN Mobile Money": "ednix_transport.api.payments.mtn_callback",
	"Orange Money": "ednix_transport.api.payments.orange_callback",
}
LATE_SUCCESS_WINDOW_MINUTES = 60


class PaymentNotAllowed(frappe.ValidationError):
	http_status_code = 409


CONFIRMED_STATES = ("Confirmed", "Partially Cancelled")


def _now():
	return now_datetime()


def _timeout_minutes() -> int:
	return cint(get_settings().payment_timeout_minutes) or 10


def _dump(data) -> str:
	try:
		return json.dumps(data, default=str, ensure_ascii=False)[:10000]
	except Exception:
		return str(data)[:10000]


def build_callback_url(payment_method: str, transaction_reference: str, raw_token: str) -> str:
	base = site_origin()
	return f"{base}/api/method/{CALLBACK_ENDPOINTS[payment_method]}?ref={transaction_reference}&token={raw_token}"


def serialize_transaction(tx) -> dict:
	from ednix_transport.payments.customer_messages import customer_message, failure_kind

	open_ = tx.payment_status in OPEN_STATUSES
	failed = tx.payment_status in (FAILED, EXPIRED, "Reversed")
	return {
		"transaction_reference": tx.transaction_reference,
		"payment_method": tx.payment_method,
		"payment_status": tx.payment_status,
		"amount": tx.amount,
		"currency": tx.currency,
		# Open: the provider's instructions. Closed: why it failed.
		"message": (
			(tx.provider_message or tx.failure_reason)
			if open_
			else (tx.failure_reason or tx.provider_message)
		)
		or "",
		# Failed: a plain explanation for the customer (low balance, not confirmed...).
		"failure_kind": (failure_kind(tx.failure_reason or tx.get("provider_status")) if failed else None),
		"customer_message": (customer_message(tx) if failed else None),
		"expires_at": str(tx.expires_at) if tx.expires_at else None,
		"booking": tx.booking,
		"needs_review": cint(tx.get("needs_review")),
		"gateway": tx.get("gateway") or DIRECT,
		# Only while the payment is open: the customer finishes it on this page.
		"checkout_url": (tx.get("checkout_url") or None) if open_ else None,
	}


# --------------------------------------------------------------------------- initiation


def initiate_payment(
	booking_name: str, payment_method: str, payer_phone: str, idempotency_key: str | None = None
) -> dict:
	"""Starts a mobile money collection for the booking's outstanding amount."""
	from ednix_transport.booking.reservation_engine import _lock_booking

	if payment_method not in MOBILE_MONEY_METHODS:
		frappe.throw(_("{0} is not a supported mobile money method.").format(payment_method))
	payer = normalize_cm_msisdn(payer_phone)
	gateway = gateway_for(payment_method)
	provider = get_provider(payment_method)  # throws if the method is disabled
	idempotency_key = (idempotency_key or "").strip()[:140] or None

	booking = _lock_booking(booking_name)
	now = _now()

	if idempotency_key:
		existing = frappe.db.get_value(
			"Transport Payment Transaction",
			{"idempotency_key": idempotency_key},
			["name", "booking"],
			as_dict=True,
		)
		if existing:
			if existing.booking != booking.name:
				frappe.throw(
					_("This idempotency key was already used for another booking."), PaymentNotAllowed
				)
			frappe.db.commit()
			return serialize_transaction(frappe.get_doc("Transport Payment Transaction", existing.name))

	if booking.booking_status != "Pending Payment" or booking.payment_status == "Paid":
		frappe.throw(_("Booking {0} is not awaiting payment.").format(booking.name), PaymentNotAllowed)
	if booking.payment_deadline and get_datetime(booking.payment_deadline) <= now:
		frappe.throw(
			_("The payment deadline for booking {0} has passed.").format(booking.name), PaymentNotAllowed
		)
	amount = flt(booking.outstanding_amount)
	if amount <= 0:
		frappe.throw(_("Booking {0} has nothing left to pay.").format(booking.name), PaymentNotAllowed)

	open_tx = frappe.get_all(
		"Transport Payment Transaction",
		filters={"booking": booking.name, "payment_status": ["in", OPEN_STATUSES], "expires_at": [">", now]},
		fields=["name", "payment_method", "payer_phone"],
		limit=1,
	)
	if open_tx:
		if open_tx[0].payment_method == payment_method and open_tx[0].payer_phone == payer:
			frappe.db.commit()
			return serialize_transaction(frappe.get_doc("Transport Payment Transaction", open_tx[0].name))
		frappe.throw(
			_(
				"A payment request is already in progress for this booking. Approve or decline it on the phone first."
			),
			PaymentNotAllowed,
		)

	raw_callback_token = secrets.token_urlsafe(24)
	expires_at = add_to_date(now, minutes=_timeout_minutes())
	tx = frappe.new_doc("Transport Payment Transaction")
	tx.company = booking.company
	tx.booking = booking.name
	tx.customer = booking.customer
	tx.transaction_reference = f"EDX{uuid.uuid4().hex[:20].upper()}"
	tx.idempotency_key = idempotency_key or uuid.uuid4().hex
	tx.payment_method = payment_method
	tx.gateway = gateway
	tx.amount = amount
	tx.currency = booking.currency
	tx.payer_phone = payer
	tx.initiated_at = now
	tx.payment_status = "Initiated"
	tx.callback_token_hash = hash_token(raw_callback_token)
	tx.expires_at = expires_at
	tx.insert(ignore_permissions=True)

	_extend_reservation(booking, expires_at)
	# Release every lock before talking to the provider.
	frappe.db.commit()

	def save_reference(reference: str):
		tx.db_set({"provider_reference": reference, "payment_status": PENDING}, update_modified=False)
		frappe.db.commit()

	# Where a hosted payment page sends the customer back (SasPay, Orange Money).
	tx.return_url = _return_url(booking.name)
	try:
		result = provider.initiate(
			tx,
			build_callback_url(payment_method, tx.transaction_reference, raw_callback_token)
			if gateway == DIRECT
			else None,
			save_reference,
		)
	except ProviderError as exc:
		frappe.db.rollback()
		_record_initiation_error(tx, exc)
		tx.reload()
		if tx.payment_status == FAILED:
			frappe.throw(_("The payment request could not be sent: {0}").format(exc), PaymentNotAllowed)
		return serialize_transaction(tx)

	tx.db_set(
		{
			"provider_reference": result.provider_reference,
			"payment_status": PENDING,
			"provider_message": (result.message or "")[:1000],
			"verification_response": _dump(result.raw),
			"checkout_url": (result.checkout_url or "")[:2000] or None,
		},
		update_modified=False,
	)
	frappe.db.commit()
	return serialize_transaction(tx)


def _return_url(booking_name: str) -> str:
	base = site_origin()
	return f"{base}/travel/manage?ref={booking_name}"


def _extend_reservation(booking, expires_at):
	"""Keeps the seats and the booking alive for the whole payment window (plus a margin)."""
	hold_until = add_to_date(expires_at, minutes=5)
	if not booking.payment_deadline or get_datetime(booking.payment_deadline) < hold_until:
		booking.db_set("payment_deadline", hold_until, update_modified=False)
	frappe.db.sql(
		"""
		UPDATE `tabSeat Hold` SET expires_at = %s
		WHERE booking = %s AND status = 'Active' AND expires_at < %s
		""",
		(hold_until, booking.name, hold_until),
	)


def _record_initiation_error(tx, exc: ProviderError):
	reference = frappe.db.get_value("Transport Payment Transaction", tx.name, "provider_reference")
	if exc.retryable and reference:
		# The request may have reached the provider: keep it open, the poller will find out.
		values = {
			"payment_status": PENDING,
			"provider_message": _("Waiting for confirmation from the provider."),
		}
	elif exc.retryable and (tx.get("gateway") or DIRECT) == SASPAY:
		# SasPay gives its id only in the answer. Resending with the same Idempotency-Key
		# returns the original payment if it was created, so the poller resends it.
		values = {"provider_message": _("Waiting for confirmation from the provider.")}
	else:
		values = {"payment_status": FAILED, "failure_reason": str(exc)[:1000]}
	values["verification_response"] = (exc.response or "")[:10000]
	frappe.db.set_value("Transport Payment Transaction", tx.name, values, update_modified=False)
	frappe.db.commit()
	frappe.log_error(
		title=f"Mobile money initiation error ({tx.payment_method})",
		message=f"{tx.name}: {exc}\n{exc.response or ''}",
	)


# --------------------------------------------------------------------------- verification


def refresh_status(tx_name: str) -> dict:
	"""Asks the provider for the transaction's status and records it (idempotent)."""
	tx = frappe.get_doc("Transport Payment Transaction", tx_name)
	if tx.payment_method not in MOBILE_MONEY_METHODS:
		return serialize_transaction(tx)
	if tx.payment_status == SUCCESSFUL:
		_ensure_booking_confirmed(tx.name)
		return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))
	if tx.payment_status == "Initiated" and not tx.provider_reference and tx.get("gateway") == SASPAY:
		return _resume_saspay_initiation(tx)
	if tx.payment_status not in (*OPEN_STATUSES, EXPIRED) or not tx.provider_reference:
		return serialize_transaction(tx)

	try:
		result = get_provider(tx.payment_method, tx.get("gateway") or DIRECT).get_status(tx)
	except ProviderError as exc:
		frappe.db.set_value(
			"Transport Payment Transaction",
			tx.name,
			{"status_checked_at": _now(), "status_check_count": cint(tx.status_check_count) + 1},
			update_modified=False,
		)
		frappe.db.commit()
		if not exc.retryable:
			frappe.log_error(
				title="Mobile money status check failed", message=f"{tx.name}: {exc}\n{exc.response or ''}"
			)
		return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))

	return apply_status(tx.name, result)


def _resume_saspay_initiation(tx) -> dict:
	"""Resends a SasPay payment whose first answer was lost, with the same Idempotency-Key."""
	if tx.expires_at and _now() > get_datetime(tx.expires_at):
		frappe.db.set_value(
			"Transport Payment Transaction",
			tx.name,
			{"payment_status": FAILED, "failure_reason": _("The request was never confirmed by SasPay.")},
			update_modified=False,
		)
		frappe.db.commit()
		return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))
	if tx.status_checked_at and get_datetime(tx.status_checked_at) > add_to_date(_now(), seconds=-20):
		return serialize_transaction(tx)
	frappe.db.set_value(
		"Transport Payment Transaction",
		tx.name,
		{"status_checked_at": _now(), "status_check_count": cint(tx.status_check_count) + 1},
		update_modified=False,
	)
	frappe.db.commit()

	def save_reference(reference: str):
		tx.db_set({"provider_reference": reference, "payment_status": PENDING}, update_modified=False)
		frappe.db.commit()

	tx.return_url = _return_url(tx.booking)
	try:
		result = get_provider(tx.payment_method, SASPAY).initiate(tx, None, save_reference)
	except ProviderError as exc:
		frappe.db.rollback()
		if not exc.retryable:
			_record_initiation_error(tx, exc)
		return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))
	tx.db_set(
		{
			"provider_reference": result.provider_reference,
			"payment_status": PENDING,
			"provider_message": (result.message or "")[:1000],
			"verification_response": _dump(result.raw),
			"checkout_url": (result.checkout_url or "")[:2000] or None,
		},
		update_modified=False,
	)
	frappe.db.commit()
	return serialize_transaction(tx)


def apply_status(tx_name: str, result: StatusResult) -> dict:
	from ednix_transport.booking.reservation_engine import _lock_booking

	booking_name = frappe.db.get_value("Transport Payment Transaction", tx_name, "booking")
	_lock_booking(booking_name)  # commit + schedule lock + booking lock
	tx = frappe.get_doc("Transport Payment Transaction", tx_name, for_update=True)
	now = _now()
	updates = {
		"status_checked_at": now,
		"status_check_count": cint(tx.status_check_count) + 1,
		"provider_status": (result.message or result.status or "")[:140],
	}

	if tx.payment_status == SUCCESSFUL:
		tx.db_set(updates, update_modified=False)
		frappe.db.commit()
		_ensure_booking_confirmed(tx.name)
		return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))

	if result.status == PENDING:
		if tx.payment_status in OPEN_STATUSES and tx.expires_at and now > get_datetime(tx.expires_at):
			updates.update(
				{
					"payment_status": EXPIRED,
					"failure_reason": _("No confirmation before the payment request timed out."),
				}
			)
		tx.db_set(updates, update_modified=False)
		frappe.db.commit()
		return serialize_transaction(tx)

	if result.status in (FAILED, EXPIRED):
		if tx.payment_status in (*OPEN_STATUSES, EXPIRED):
			updates.update(
				{"payment_status": result.status, "failure_reason": (result.message or result.status)[:1000]}
			)
			updates["verification_response"] = _dump(result.raw)
		tx.db_set(updates, update_modified=False)
		frappe.db.commit()
		return serialize_transaction(tx)

	# SUCCESSFUL at the provider.
	updates["verification_response"] = _dump(result.raw)
	if result.provider_transaction_id:
		updates["provider_transaction_id"] = str(result.provider_transaction_id)[:140]

	problem = None
	if tx.payment_status not in (*OPEN_STATUSES, EXPIRED):
		problem = _("Provider reports success but the transaction was already {0}.").format(tx.payment_status)
	elif result.amount is not None and flt(result.amount) + 0.005 < flt(tx.amount):
		problem = _("Provider confirmed {0} but {1} was requested.").format(result.amount, tx.amount)
	elif result.currency and not _currency_matches(tx, result.currency):
		problem = _("Provider confirmed currency {0} but {1} was requested.").format(
			result.currency, tx.currency
		)

	if problem:
		updates.update({"payment_status": "Under Review", "needs_review": 1, "failure_reason": problem})
		tx.db_set(updates, update_modified=False)
		frappe.db.commit()
		frappe.log_error(title="Mobile money payment needs review", message=f"{tx.name}: {problem}")
		return serialize_transaction(tx)

	updates.update({"payment_status": SUCCESSFUL, "verified_at": now, "failure_reason": None})
	if result.fee:
		updates["gateway_fee"] = flt(result.fee)
	tx.db_set(updates, update_modified=False)
	frappe.db.commit()  # the money is recorded even if confirmation below fails
	_ensure_booking_confirmed(tx.name)
	return serialize_transaction(frappe.get_doc("Transport Payment Transaction", tx.name))


def _currency_matches(tx, provider_currency: str) -> bool:
	if provider_currency == tx.currency:
		return True
	if (tx.get("gateway") or DIRECT) == SASPAY:
		return False  # we always charge in the booking's currency
	settings = get_settings()
	return (
		tx.payment_method == "MTN Mobile Money"
		and settings.mtn_environment != "Production"
		and provider_currency == (settings.mtn_sandbox_currency or "EUR")
	)


def _ensure_booking_confirmed(tx_name: str):
	from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting

	tx = frappe.db.get_value(
		"Transport Payment Transaction",
		tx_name,
		["name", "booking", "payment_entry", "needs_review"],
		as_dict=True,
	)
	if tx.needs_review:
		return
	if tx.payment_entry and frappe.db.get_value("Transport Booking", tx.booking, "booking_status") in (
		*CONFIRMED_STATES,
		"Cancelled",
	):
		return
	try:
		confirm_booking_and_post_accounting(tx.booking, payment_transaction_name=tx.name)
	except Exception as exc:
		frappe.db.rollback()
		message = _("Payment received but the booking could not be confirmed: {0}").format(exc)
		frappe.db.set_value(
			"Transport Payment Transaction",
			tx.name,
			{"needs_review": 1, "failure_reason": message[:1000]},
			update_modified=False,
		)
		frappe.get_doc("Transport Booking", tx.booking).add_comment("Comment", message)
		frappe.db.commit()
		frappe.log_error(
			title="Paid booking could not be confirmed",
			message=f"{tx.name} / {tx.booking}\n{frappe.get_traceback()}",
		)


# --------------------------------------------------------------------------- callbacks & polling


def handle_callback(payment_method: str, transaction_reference: str | None, token: str | None):
	"""Validates the callback secret and schedules a verified status check."""
	if not transaction_reference or not token:
		raise frappe.PermissionError
	tx = frappe.db.get_value(
		"Transport Payment Transaction",
		{"transaction_reference": transaction_reference},
		["name", "callback_token_hash", "payment_method"],
		as_dict=True,
	)
	if not tx or tx.payment_method != payment_method or not verify_token(token, tx.callback_token_hash):
		raise frappe.PermissionError

	frappe.enqueue(
		"ednix_transport.payments.gateway.refresh_status",
		queue="short",
		tx_name=tx.name,
		job_id=f"ednix-payment-status-{tx.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		now=bool(frappe.flags.in_test),
	)
	return tx.name


def handle_saspay_webhook(raw_body: bytes, signature: str | None, timestamp: str | None) -> dict:
	"""Checks a SasPay webhook's signature and age, then verifies the status through the API.

	The body only says *which* payment or payout changed; nothing in it is recorded.

	Anything that is not a correctly signed event is answered ``ignored`` (HTTP 200) and
	does nothing. SasPay checks that the URL answers when the webhook is added, before
	the signing secret is known here, and a refusal made that check fail."""
	from ednix_transport.payments.providers.saspay import verify_webhook_signature

	settings = get_settings()
	if not cint(settings.get("enable_saspay")):
		return {"status": "ignored"}
	secret = settings.get_password("saspay_webhook_secret", raise_exception=False) or ""
	if not verify_webhook_signature(secret, raw_body, signature, timestamp):
		if signature:
			_log_bad_webhook_signature(bool(secret))
		return {"status": "ignored"}
	try:
		payload = json.loads(raw_body or b"{}")
	except ValueError:
		return {"status": "ignored"}
	event = str(payload.get("event") or "")
	data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
	object_id = str(data.get("id") or "").strip()
	if not event.startswith("transaction.") or not object_id:
		return {"status": "ignored"}

	tx_name = frappe.db.get_value(
		"Transport Payment Transaction", {"provider_reference": object_id, "gateway": SASPAY}, "name"
	)
	if tx_name:
		# Verified right away, so a successful payment confirms the booking, issues the tickets
		# and posts the invoice and payment entry even when the background workers are busy or
		# down. If that fails here, a background job (and the poller) tries again.
		try:
			refresh_status(tx_name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="SasPay webhook: status check failed", message=frappe.get_traceback())
			frappe.enqueue(
				"ednix_transport.payments.gateway.refresh_status",
				queue="short",
				tx_name=tx_name,
				job_id=f"ednix-payment-status-{tx_name}",
				deduplicate=True,
				enqueue_after_commit=True,
			)
		return {"status": "received", "transaction": tx_name}

	refund = frappe.db.get_value("Transport Refund", {"saspay_payout_id": object_id}, "name")
	if refund:
		frappe.enqueue(
			"ednix_transport.payments.payouts.refresh_payout",
			queue="short",
			refund_name=refund,
			job_id=f"ednix-payout-status-{refund}",
			deduplicate=True,
			enqueue_after_commit=True,
			now=bool(frappe.flags.in_test),
		)
		return {"status": "received", "refund": refund}
	# Not ours (another shop on the same SasPay account): acknowledge, so SasPay stops retrying.
	return {"status": "ignored"}


def _log_bad_webhook_signature(has_secret: bool):
	"""A signed webhook that does not match: usually a different secret here and in SasPay.
	Logged at most every 10 minutes, so a flood cannot fill the Error Log."""
	key = "ednix_transport:saspay_bad_signature_logged"
	if frappe.cache.get_value(key):
		return
	frappe.cache.set_value(key, 1, expires_in_sec=600)
	frappe.log_error(
		title="SasPay webhook signature does not match",
		message=(
			"A SasPay webhook arrived with a signature that does not match the Webhook Signing Secret "
			"in Mobile Money Settings (or its timestamp is more than 5 minutes off this server's clock). "
			"It was ignored. Copy the webhook's secret from the SasPay dashboard into Mobile Money Settings, "
			"or set the same secret in SasPay with 'Changer le secret'."
			if has_secret
			else "A SasPay webhook arrived, but no Webhook Signing Secret is set in Mobile Money Settings. "
			"It was ignored. Copy the webhook's secret from the SasPay dashboard."
		),
	)


def poll_open_transactions() -> int:
	"""Scheduler job: callbacks get lost, so open requests are also checked by polling."""
	now = _now()
	recent_check = add_to_date(now, seconds=-50)
	names = frappe.db.sql(
		"""
		SELECT name FROM `tabTransport Payment Transaction`
		WHERE payment_method IN %(methods)s
		  AND provider_reference IS NOT NULL AND provider_reference != ''
		  AND (
		        (payment_status IN ('Initiated', 'Pending')
		         AND (status_checked_at IS NULL OR status_checked_at < %(recent_check)s))
		     OR (payment_status = 'Expired' AND expires_at > %(late_window)s
		         AND (status_checked_at IS NULL OR status_checked_at < %(slow_check)s))
		  )
		ORDER BY initiated_at ASC
		LIMIT 50
		""",
		{
			"methods": MOBILE_MONEY_METHODS,
			"recent_check": recent_check,
			"late_window": add_to_date(now, minutes=-LATE_SUCCESS_WINDOW_MINUTES),
			"slow_check": add_to_date(now, minutes=-10),
		},
		pluck=True,
	)
	for name in names:
		try:
			refresh_status(name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="Mobile money polling error", message=f"{name}\n{frappe.get_traceback()}")

	# SasPay requests whose answer was lost are resent with the same idempotency key.
	for name in frappe.get_all(
		"Transport Payment Transaction",
		filters={
			"gateway": SASPAY,
			"payment_status": "Initiated",
			"provider_reference": ["is", "not set"],
		},
		pluck="name",
		limit=20,
	):
		try:
			refresh_status(name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="SasPay resend error", message=f"{name}\n{frappe.get_traceback()}")

	# Paid but never confirmed (the process stopped between recording the money and confirming):
	# confirm the booking and post the invoice and payment entry now.
	for name in frappe.get_all(
		"Transport Payment Transaction",
		filters={
			"payment_method": ["in", MOBILE_MONEY_METHODS],
			"payment_status": SUCCESSFUL,
			"payment_entry": ["is", "not set"],
			"needs_review": 0,
			"verified_at": [">", add_to_date(now, days=-2)],
		},
		pluck="name",
		limit=20,
	):
		try:
			_ensure_booking_confirmed(name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="Paid booking confirmation error", message=f"{name}\n{frappe.get_traceback()}"
			)

	# Requests that never got a provider reference (crashed before sending) are dead.
	stale = frappe.get_all(
		"Transport Payment Transaction",
		filters={
			"payment_method": ["in", MOBILE_MONEY_METHODS],
			"payment_status": "Initiated",
			"provider_reference": ["is", "not set"],
			"initiated_at": ["<", add_to_date(now, minutes=-5)],
			"gateway": ["!=", SASPAY],
		},
		pluck="name",
	)
	for name in stale:
		frappe.db.set_value(
			"Transport Payment Transaction",
			name,
			{"payment_status": FAILED, "failure_reason": _("The request was never sent to the provider.")},
			update_modified=False,
		)
	frappe.db.commit()

	from ednix_transport.payments.payouts import poll_pending_payouts

	poll_pending_payouts()
	return len(names)


def booking_has_open_payment(booking_name: str) -> bool:
	return bool(
		frappe.db.exists(
			"Transport Payment Transaction",
			{"booking": booking_name, "payment_status": ["in", OPEN_STATUSES]},
		)
	)
