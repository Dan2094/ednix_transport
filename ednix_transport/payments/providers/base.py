from dataclasses import dataclass, field

import frappe

# Statuses this app uses on Transport Payment Transaction.
PENDING = "Pending"
SUCCESSFUL = "Successful"
FAILED = "Failed"
EXPIRED = "Expired"


class ProviderError(Exception):
	"""A provider call failed. ``retryable`` is True for timeouts and 5xx answers."""

	def __init__(self, message: str, retryable: bool = False, response: str | None = None):
		super().__init__(message)
		self.retryable = retryable
		self.response = response


@dataclass
class InitiationResult:
	provider_reference: str
	status: str = PENDING
	message: str = ""
	raw: dict = field(default_factory=dict)
	checkout_url: str | None = None  # set when the customer must finish on a hosted page


@dataclass
class StatusResult:
	status: str
	provider_transaction_id: str | None = None
	amount: float | None = None
	currency: str | None = None
	message: str = ""
	raw: dict = field(default_factory=dict)
	fee: float = 0.0  # fee the gateway kept from the merchant, if any


class PaymentProvider:
	"""Interface every mobile money provider implements."""

	payment_method: str = ""
	gateway: str = "Direct"

	def __init__(self, settings):
		self.settings = settings

	@property
	def timeout(self) -> int:
		return int(self.settings.request_timeout_seconds or 30)

	def initiate(self, tx, callback_url: str | None, save_reference) -> InitiationResult:
		"""Asks the customer to pay. Must call ``save_reference(ref)`` *before* the request
		that can move money, so a timeout after that point is recoverable by polling."""
		raise NotImplementedError

	def get_status(self, tx) -> StatusResult:
		raise NotImplementedError

	# -- helpers ---------------------------------------------------------------

	def http(self, method: str, url: str, **kwargs):
		import requests

		try:
			response = requests.request(method, url, timeout=self.timeout, **kwargs)
		except requests.Timeout as exc:
			raise ProviderError(f"{self.payment_method}: request timed out", retryable=True) from exc
		except requests.RequestException as exc:
			raise ProviderError(
				f"{self.payment_method}: connection error ({exc.__class__.__name__})", retryable=True
			) from exc
		return response

	@staticmethod
	def response_json(response) -> dict:
		try:
			data = response.json()
		except ValueError:
			return {}
		return data if isinstance(data, dict) else {"data": data}

	def raise_for_status(self, response, action: str):
		if response.status_code < 400:
			return
		body = (response.text or "")[:1000]
		raise ProviderError(
			f"{self.payment_method}: {action} failed with HTTP {response.status_code}",
			retryable=response.status_code >= 500 or response.status_code == 429,
			response=body,
		)

	def cached_token(self, cache_key: str, fetch):
		"""Caches an OAuth access token until shortly before it expires."""
		token = frappe.cache.get_value(cache_key)
		if token:
			return token
		token, expires_in = fetch()
		frappe.cache.set_value(cache_key, token, expires_in_sec=max(int(expires_in or 3600) - 60, 60))
		return token

	def clear_token(self, cache_key: str):
		frappe.cache.delete_value(cache_key)
