"""MTN Mobile Money Open API — Collection product (RequestToPay).

Docs: https://momodeveloper.mtn.com (Collection: /collection/token/,
/collection/v1_0/requesttopay, /collection/v1_0/requesttopay/{referenceId}).
"""

import uuid

from frappe.utils import flt

from ednix_transport.payments.phone import normalize_cm_msisdn
from ednix_transport.payments.providers.base import (
	FAILED,
	PENDING,
	SUCCESSFUL,
	InitiationResult,
	PaymentProvider,
	ProviderError,
	StatusResult,
)

STATUS_MAP = {
	"SUCCESSFUL": SUCCESSFUL,
	"FAILED": FAILED,
	"REJECTED": FAILED,
	"TIMEOUT": FAILED,
	"PENDING": PENDING,
}


class MTNMoMoProvider(PaymentProvider):
	payment_method = "MTN Mobile Money"

	@property
	def base_url(self) -> str:
		return (self.settings.mtn_base_url or "https://sandbox.momodeveloper.mtn.com").rstrip("/")

	@property
	def is_sandbox(self) -> bool:
		return self.settings.mtn_environment != "Production"

	def _subscription_key(self) -> str:
		return self.settings.get_password("mtn_subscription_key", raise_exception=False) or ""

	def _token_cache_key(self) -> str:
		return f"ednix_transport:mtn_token:{self.settings.mtn_api_user}:{self.base_url}"

	def _fetch_token(self):
		response = self.http(
			"POST",
			f"{self.base_url}/collection/token/",
			auth=(
				self.settings.mtn_api_user or "",
				self.settings.get_password("mtn_api_key", raise_exception=False) or "",
			),
			headers={"Ocp-Apim-Subscription-Key": self._subscription_key()},
		)
		self.raise_for_status(response, "access token")
		data = self.response_json(response)
		if not data.get("access_token"):
			raise ProviderError("MTN Mobile Money: no access token in response")
		return data["access_token"], data.get("expires_in")

	def _headers(self) -> dict:
		token = self.cached_token(self._token_cache_key(), self._fetch_token)
		return {
			"Authorization": f"Bearer {token}",
			"X-Target-Environment": self.settings.mtn_target_environment or "sandbox",
			"Ocp-Apim-Subscription-Key": self._subscription_key(),
		}

	def _call(self, method, path, **kwargs):
		extra_headers = kwargs.pop("headers", {})
		response = self.http(
			method, f"{self.base_url}{path}", headers={**self._headers(), **extra_headers}, **kwargs
		)
		if response.status_code == 401:
			# Token revoked or expired early: refresh once (same X-Reference-Id, so no double charge).
			self.clear_token(self._token_cache_key())
			response = self.http(
				method, f"{self.base_url}{path}", headers={**self._headers(), **extra_headers}, **kwargs
			)
		return response

	def initiate(self, tx, callback_url: str | None, save_reference) -> InitiationResult:
		reference_id = str(uuid.uuid4())
		currency = (self.settings.mtn_sandbox_currency or "EUR") if self.is_sandbox else tx.currency
		body = {
			"amount": str(int(flt(tx.amount))) if flt(tx.amount).is_integer() else f"{flt(tx.amount):.2f}",
			"currency": currency,
			"externalId": tx.transaction_reference,
			"payer": {"partyIdType": "MSISDN", "partyId": normalize_cm_msisdn(tx.payer_phone)},
			"payerMessage": f"Ticket {tx.booking}"[:160],
			"payeeNote": f"Booking {tx.booking}"[:160],
		}
		headers = {"X-Reference-Id": reference_id, "Content-Type": "application/json"}
		if callback_url and self.settings.mtn_send_callback_url and not self.is_sandbox:
			headers["X-Callback-Url"] = callback_url

		save_reference(reference_id)
		response = self._call("POST", "/collection/v1_0/requesttopay", json=body, headers=headers)
		# 202 Accepted is the documented success answer.
		self.raise_for_status(response, "request to pay")
		return InitiationResult(
			provider_reference=reference_id,
			status=PENDING,
			message="Payment request sent. Approve it on your phone (MTN MoMo).",
			raw={"http_status": response.status_code, "request": {**body, "payer": "***"}},
		)

	def get_status(self, tx) -> StatusResult:
		if not tx.provider_reference:
			raise ProviderError("MTN Mobile Money: transaction has no reference id")
		response = self._call("GET", f"/collection/v1_0/requesttopay/{tx.provider_reference}")
		if response.status_code == 404:
			return StatusResult(status=FAILED, message="Request not found at MTN", raw={"http_status": 404})
		self.raise_for_status(response, "status lookup")
		data = self.response_json(response)
		provider_status = (data.get("status") or "").upper()
		reason = data.get("reason")
		if isinstance(reason, dict):
			reason = reason.get("message") or reason.get("code")
		return StatusResult(
			status=STATUS_MAP.get(provider_status, PENDING),
			provider_transaction_id=data.get("financialTransactionId"),
			amount=flt(data["amount"]) if data.get("amount") not in (None, "") else None,
			currency=data.get("currency"),
			message=str(reason or provider_status or ""),
			raw=data,
		)
