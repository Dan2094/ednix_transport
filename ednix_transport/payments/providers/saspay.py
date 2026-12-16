"""SasPay — one API for MTN MoMo and Orange Money Cameroon (and other countries).

Docs: https://docs.saspay.me (OpenAPI: /api-reference/openapi.json).

Collection ("softpay"): POST /payments/softpay/ with the network (``mtn_cm``,
``orange_cm``) and the payer's number. SasPay either pushes a prompt to the phone, or
returns a ``checkout_url`` the customer must be sent to (normal for Orange Money):
both cases are handled. The status is always read from GET /payments/{id}/verify/,
which asks the operator again while the payment is PENDING.

Payout (refunds): POST /payouts/initialize/ then GET /payouts/{id}/verify/. SasPay
only accepts payouts from a whitelisted server IP.

Webhooks are signed: X-Webhook-Signature = hex HMAC-SHA256 of
"{X-Webhook-Timestamp}.{raw body}" with the webhook's signing secret. A webhook is
only a hint here: the status is verified through the API before anything is recorded.

Sandbox vs live is chosen by the base URL, never by the key prefix.
"""

import hashlib
import hmac
import time

from frappe.utils import flt

from ednix_transport.payments.phone import local_msisdn, normalize_cm_msisdn
from ednix_transport.payments.providers.base import (
	FAILED,
	PENDING,
	SUCCESSFUL,
	InitiationResult,
	PaymentProvider,
	ProviderError,
	StatusResult,
)

LIVE_URL = "https://api.saspay.me/api/v1"
SANDBOX_URL = "https://sandbox-api.saspay.me/api/v1"
COUNTRY = "CM"
NETWORKS = {"MTN Mobile Money": "mtn_cm", "Orange Money": "orange_cm"}
FEE_MODES = {"Customer Pays Fees": "ADD_ON", "Company Pays Fees": "DEDUCTED"}
STATUS_MAP = {"SUCCESS": SUCCESSFUL, "FAILED": FAILED, "CANCELLED": FAILED, "PENDING": PENDING}
WEBHOOK_TOLERANCE_SECONDS = 300


def base_url(settings) -> str:
	return SANDBOX_URL if (settings.saspay_environment or "Sandbox") == "Sandbox" else LIVE_URL


def verify_webhook_signature(
	secret: str, raw_body: bytes, signature: str | None, timestamp: str | None, now: float | None = None
) -> bool:
	"""Checks the age (5 minutes) and the HMAC of a webhook, in constant time."""
	if not secret or not signature or not timestamp:
		return False
	try:
		age = abs((now if now is not None else time.time()) - int(timestamp))
	except (TypeError, ValueError):
		return False
	if age > WEBHOOK_TOLERANCE_SECONDS:
		return False
	signed = f"{timestamp}.".encode() + (raw_body or b"")
	expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected, signature.strip().lower())


def _split_name(full_name: str) -> tuple[str, str]:
	parts = (full_name or "").split()
	if not parts:
		return "Client", "Client"
	if len(parts) == 1:
		return parts[0], parts[0]
	return " ".join(parts[:-1]), parts[-1]


def _money(value) -> str:
	"""SasPay wants decimal strings, never floats. XAF has no cents."""
	return f"{flt(value):.2f}"


class SasPayProvider(PaymentProvider):
	"""Collects ``payment_method`` (MTN or Orange) through SasPay."""

	gateway = "SasPay"

	def __init__(self, settings, payment_method: str | None = None):
		super().__init__(settings)
		self.payment_method = payment_method or "SasPay"

	@property
	def base_url(self) -> str:
		return base_url(self.settings)

	@property
	def live(self) -> bool:
		return (self.settings.saspay_environment or "Sandbox") == "Live"

	def charge_currency(self, currency: str | None) -> str:
		"""Cameroon numbers are charged in XAF. Only the sandbox accepts another currency
		(SasPay converts it), so a test company in USD or EUR can still be tried."""
		currency = currency or "XAF"
		if currency != "XAF" and self.live:
			raise ProviderError(
				f"SasPay charges Cameroon numbers in XAF only; this booking is in {currency}."
			)
		return currency

	def _headers(self, idempotency_key: str | None = None) -> dict:
		key = self.settings.get_password("saspay_secret_key", raise_exception=False) or ""
		headers = {
			"Authorization": f"Bearer {key}",
			"Content-Type": "application/json",
			"Accept": "application/json",
		}
		if idempotency_key:
			headers["Idempotency-Key"] = idempotency_key[:255]
		return headers

	def _call(self, method: str, path: str, action: str, idempotency_key: str | None = None, **kwargs):
		response = self.http(
			method, f"{self.base_url}{path}", headers=self._headers(idempotency_key), **kwargs
		)
		body = self.response_json(response)
		if response.status_code >= 400 or body.get("success") is False:
			raise ProviderError(
				f"SasPay: {action} refused ({_error_text(body) or f'HTTP {response.status_code}'})",
				# 409 = same idempotency key still running: asking again later is safe.
				retryable=response.status_code >= 500 or response.status_code in (409, 429),
				response=(response.text or "")[:1000],
			)
		# Every answer is wrapped as {"success", "data", "code"}.
		data = body.get("data") if isinstance(body.get("data"), dict) else body
		return data

	def _customer(self, tx) -> dict:
		import frappe

		booking = (
			frappe.db.get_value(
				"Transport Booking", tx.booking, ["customer_name", "customer_email"], as_dict=True
			)
			or frappe._dict()
		)
		first, last = _split_name(booking.customer_name)
		return {
			"email": (booking.customer_email or self.settings.saspay_default_email or "").strip(),
			"first_name": first[:60],
			"last_name": last[:60],
			"phone": f"+{normalize_cm_msisdn(tx.payer_phone)}",
		}

	# ------------------------------------------------------------------ collection

	def initiate(self, tx, callback_url: str | None, save_reference) -> InitiationResult:
		network = NETWORKS.get(tx.payment_method)
		if not network:
			raise ProviderError(f"SasPay: {tx.payment_method} is not routed through SasPay")
		currency = self.charge_currency(tx.currency)
		body = {
			"amount": _money(tx.amount),
			"currency": currency,
			"country": COUNTRY,
			"network": network,
			"description": f"Ticket {tx.booking}"[:120],
			"customer": self._customer(tx),
			"metadata": {"transaction_reference": tx.transaction_reference, "booking": tx.booking},
		}
		fee_mode = FEE_MODES.get(self.settings.saspay_fee_mode or "")
		if fee_mode:
			body["fee_charge_mode"] = fee_mode
		return_url = getattr(tx, "return_url", None)
		if return_url:
			body["return_url"] = return_url

		# No reference exists before SasPay answers, so the idempotency key is what makes
		# a retry after a timeout safe: the same key returns the original payment.
		data = self._call(
			"POST", "/payments/softpay/", "payment request", idempotency_key=tx.idempotency_key, json=body
		)
		payment_id = data.get("id")
		if not payment_id:
			raise ProviderError("SasPay: no payment id returned", response=str(data)[:1000])
		save_reference(str(payment_id))
		status = STATUS_MAP.get((data.get("status") or "PENDING").upper(), PENDING)
		if status == FAILED:
			raise ProviderError(f"SasPay: payment refused ({data.get('message') or 'FAILED'})")
		checkout_url = (data.get("checkout_url") or "").strip()
		instructions = data.get("instructions") or []
		if isinstance(instructions, list):
			instructions = " ".join(str(i) for i in instructions if i)
		return InitiationResult(
			provider_reference=str(payment_id),
			status=PENDING,
			message=instructions
			or (
				"Finish the payment on the payment page."
				if checkout_url
				else "Payment request sent. Approve it on your phone."
			),
			raw=data,
			checkout_url=checkout_url or None,
		)

	def get_status(self, tx) -> StatusResult:
		if not tx.provider_reference:
			raise ProviderError("SasPay: transaction has no payment id")
		data = self._call("GET", f"/payments/{tx.provider_reference}/verify/", "status lookup")
		provider_status = (data.get("status") or "").upper()
		requested = data.get("requested_amount")
		status = STATUS_MAP.get(provider_status, PENDING)
		message = provider_status
		if status == FAILED:
			reason = self.failure_reason(tx.provider_reference)
			if reason:
				message = f"{provider_status}: {reason}"
		return StatusResult(
			status=status,
			provider_transaction_id=data.get("external_reference") or data.get("reference"),
			amount=flt(requested) if requested not in (None, "") else None,
			currency=data.get("currency"),
			message=message,
			raw=data,
			fee=_fee(data),
		)

	def failure_reason(self, transaction_id: str) -> str:
		"""Why SasPay says a payment failed: the last attempt's error message, or the reason
		logged with the move to FAILED. Best effort: an error here never hides the status."""
		try:
			data = self._call("GET", f"/transactions/{transaction_id}/", "transaction detail")
		except ProviderError:
			return ""
		for attempt in reversed(data.get("attempts") or []):
			if isinstance(attempt, dict) and attempt.get("error_message"):
				code = attempt.get("error_code") or ""
				return f"{attempt['error_message']}{f' ({code})' if code else ''}"[:300]
		for log in reversed(data.get("status_logs") or []):
			if (
				isinstance(log, dict)
				and log.get("reason")
				and (log.get("to_status") or "").upper() != "SUCCESS"
			):
				return str(log["reason"])[:300]
		return ""

	# ------------------------------------------------------------------ payout (refunds)

	def initiate_payout(
		self, *, amount, currency: str, payout_method: str, phone: str, name: str, description: str, key: str
	) -> dict:
		network = NETWORKS.get(payout_method)
		if not network:
			raise ProviderError(f"SasPay: cannot pay out by {payout_method}")
		currency = self.charge_currency(currency)
		first, last = _split_name(name)
		msisdn = normalize_cm_msisdn(phone)
		body = {
			"amount": _money(amount),
			"currency": currency,
			"country": COUNTRY,
			"method": network,
			"description": description[:120],
			"customer": {"first_name": first[:60], "last_name": last[:60], "phone": f"+{msisdn}"},
			"recipient": {"msisdn": local_msisdn(msisdn)},
		}
		data = self._call("POST", "/payouts/initialize/", "payout", idempotency_key=key, json=body)
		if not data.get("id"):
			raise ProviderError("SasPay: no payout id returned", response=str(data)[:1000])
		return data

	def get_payout_status(self, payout_id: str) -> StatusResult:
		data = self._call("GET", f"/payouts/{payout_id}/verify/", "payout status lookup")
		provider_status = (data.get("status") or "").upper()
		return StatusResult(
			status=STATUS_MAP.get(provider_status, PENDING),
			provider_transaction_id=data.get("external_reference") or data.get("reference"),
			amount=flt(data["requested_amount"]) if data.get("requested_amount") not in (None, "") else None,
			currency=data.get("currency"),
			message=provider_status,
			raw=data,
			fee=_fee(data),
		)


def _fee(data: dict) -> float:
	"""The fee SasPay keeps from the merchant (only when the company pays the fees)."""
	if (data.get("fee_charge_mode") or "").upper() != "DEDUCTED":
		return 0.0
	return max(flt(data.get("requested_amount")) - flt(data.get("net_amount")), 0.0)


def _error_text(body: dict) -> str:
	error = body.get("error")
	if isinstance(error, dict):
		if error.get("message"):
			return f"{error.get('code') or ''} {error['message']}".strip()
		# Validation errors: {"field": ["message"]}
		return "; ".join(
			f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in error.items()
		)
	if body.get("message") and body.get("code"):
		return f"{body.get('code')} {body.get('message')}"
	return str(error or body.get("message") or "")
