"""Orange Money Cameroon — Merchant Payment (USSD push) API.

Flow: POST /token (client credentials) -> POST /omcoreapis/1.0.2/mp/init (payToken)
-> POST /omcoreapis/1.0.2/mp/pay (customer gets a PIN prompt)
-> GET /omcoreapis/1.0.2/mp/paymentstatus/{payToken}.

Orange Cameroon supplies the credentials, X-AUTH-TOKEN and merchant number/PIN on
onboarding; confirm the base URL and API version they give you match the settings.
"""

from frappe.utils import flt

from ednix_transport.payments.phone import local_msisdn
from ednix_transport.payments.providers.base import (
	EXPIRED,
	FAILED,
	PENDING,
	SUCCESSFUL,
	InitiationResult,
	PaymentProvider,
	ProviderError,
	StatusResult,
)

API = "/omcoreapis/1.0.2"

# Orange spells it "SUCCESSFULL"; accept the correct spelling too.
STATUS_MAP = {
	"SUCCESSFULL": SUCCESSFUL,
	"SUCCESSFUL": SUCCESSFUL,
	"SUCCESS": SUCCESSFUL,
	"FAILED": FAILED,
	"CANCELLED": FAILED,
	"EXPIRED": EXPIRED,
	"PENDING": PENDING,
	"INITIATED": PENDING,
}


class OrangeMoneyProvider(PaymentProvider):
	payment_method = "Orange Money"

	@property
	def base_url(self) -> str:
		return (self.settings.orange_base_url or "https://api-s1.orange.cm").rstrip("/")

	def _token_cache_key(self) -> str:
		return f"ednix_transport:orange_token:{self.settings.orange_username}:{self.base_url}"

	def _fetch_token(self):
		response = self.http(
			"POST",
			f"{self.base_url}/token",
			auth=(
				self.settings.orange_username or "",
				self.settings.get_password("orange_password", raise_exception=False) or "",
			),
			data={"grant_type": "client_credentials"},
			headers={"Content-Type": "application/x-www-form-urlencoded"},
		)
		self.raise_for_status(response, "access token")
		data = self.response_json(response)
		if not data.get("access_token"):
			raise ProviderError("Orange Money: no access token in response")
		return data["access_token"], data.get("expires_in")

	def _headers(self) -> dict:
		token = self.cached_token(self._token_cache_key(), self._fetch_token)
		return {
			"Authorization": f"Bearer {token}",
			"X-AUTH-TOKEN": self.settings.get_password("orange_x_auth_token", raise_exception=False) or "",
			"Content-Type": "application/json",
			"Accept": "application/json",
		}

	def _call(self, method, path, **kwargs):
		response = self.http(method, f"{self.base_url}{API}{path}", headers=self._headers(), **kwargs)
		if response.status_code == 401:
			self.clear_token(self._token_cache_key())
			response = self.http(method, f"{self.base_url}{API}{path}", headers=self._headers(), **kwargs)
		return response

	def initiate(self, tx, callback_url: str | None, save_reference) -> InitiationResult:
		charge_currency = self.settings.orange_currency or "XAF"
		if tx.currency and tx.currency != charge_currency:
			raise ProviderError(
				f"Orange Money charges in {charge_currency} only; this booking is in {tx.currency}."
			)
		response = self._call("POST", "/mp/init")
		self.raise_for_status(response, "payment init")
		pay_token = (self.response_json(response).get("data") or {}).get("payToken")
		if not pay_token:
			raise ProviderError("Orange Money: no payToken returned by mp/init")
		save_reference(pay_token)

		body = {
			"notifUrl": callback_url or "",
			"channelUserMsisdn": self.settings.orange_channel_msisdn or "",
			"amount": str(int(round(flt(tx.amount)))),
			"subscriberMsisdn": local_msisdn(tx.payer_phone),
			"pin": self.settings.get_password("orange_channel_pin", raise_exception=False) or "",
			"orderId": tx.transaction_reference,
			"description": f"Ticket {tx.booking}"[:120],
			"payToken": pay_token,
		}
		response = self._call("POST", "/mp/pay", json=body)
		data = self.response_json(response)
		payment = data.get("data") or {}
		if response.status_code >= 400 or (payment.get("status") or "").upper() == "FAILED":
			message = payment.get("inittxnmessage") or data.get("message") or f"HTTP {response.status_code}"
			raise ProviderError(
				f"Orange Money: payment request refused ({message})",
				retryable=response.status_code >= 500,
				response=(response.text or "")[:1000],
			)
		return InitiationResult(
			provider_reference=pay_token,
			status=PENDING,
			message=payment.get("inittxnmessage")
			or "Payment request sent. Confirm it with your Orange Money PIN.",
			raw=_redact(data),
		)

	def get_status(self, tx) -> StatusResult:
		if not tx.provider_reference:
			raise ProviderError("Orange Money: transaction has no payToken")
		response = self._call("GET", f"/mp/paymentstatus/{tx.provider_reference}")
		self.raise_for_status(response, "status lookup")
		data = self.response_json(response)
		payment = data.get("data") or {}
		provider_status = (payment.get("status") or "").upper()
		return StatusResult(
			status=STATUS_MAP.get(provider_status, PENDING),
			provider_transaction_id=payment.get("txnid"),
			amount=flt(payment["amount"]) if payment.get("amount") not in (None, "") else None,
			message=payment.get("confirmtxnmessage") or payment.get("inittxnmessage") or provider_status,
			raw=_redact(data),
		)


def _redact(data: dict) -> dict:
	"""Never keep the merchant PIN (echoed by some endpoints) in stored responses."""
	if isinstance(data, dict):
		return {k: ("***" if k.lower() == "pin" else _redact(v)) for k, v in data.items()}
	return data
