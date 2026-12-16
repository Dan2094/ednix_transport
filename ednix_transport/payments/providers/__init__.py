import frappe
from frappe import _
from frappe.utils import cint

from ednix_transport.payments.providers.base import PaymentProvider, ProviderError  # noqa: F401

DIRECT = "Direct"
SASPAY = "SasPay"


def get_settings():
	return frappe.get_cached_doc("Mobile Money Settings")


def site_origin(url: str | None = None) -> str:
	"""``https://host[:port]`` of the public site: any path (e.g. ``/travel``) is dropped,
	because API endpoints and website pages are both served from the site's root."""
	from urllib.parse import urlsplit

	from frappe.utils import get_url

	raw = (url if url is not None else get_settings().callback_base_url) or get_url()
	parts = urlsplit(raw.strip())
	if not parts.scheme or not parts.netloc:
		return raw.strip().rstrip("/")
	return f"{parts.scheme}://{parts.netloc}"


def saspay_routes(payment_method: str, settings=None) -> bool:
	"""True when new payments for this method go through SasPay."""
	settings = settings or get_settings()
	if not cint(settings.get("enable_saspay")):
		return False
	if payment_method == "MTN Mobile Money":
		return bool(cint(settings.get("saspay_route_mtn")))
	if payment_method == "Orange Money":
		return bool(cint(settings.get("saspay_route_orange")))
	return False


def method_enabled(payment_method: str, settings=None) -> bool:
	settings = settings or get_settings()
	if saspay_routes(payment_method, settings):
		return True
	if payment_method == "MTN Mobile Money":
		return bool(cint(settings.enable_mtn))
	if payment_method == "Orange Money":
		return bool(cint(settings.enable_orange))
	return False


def gateway_for(payment_method: str) -> str:
	return SASPAY if saspay_routes(payment_method) else DIRECT


def get_provider(payment_method: str, gateway: str | None = None) -> PaymentProvider:
	"""The provider for a new payment (``gateway`` None) or for an existing one.

	An existing transaction keeps the gateway it was sent through, even if the
	settings change afterwards, so it can always be checked and confirmed."""
	from ednix_transport.payments.providers.mtn_momo import MTNMoMoProvider
	from ednix_transport.payments.providers.orange_money import OrangeMoneyProvider
	from ednix_transport.payments.providers.saspay import SasPayProvider

	settings = get_settings()
	if gateway is None:
		gateway = gateway_for(payment_method)
		if gateway == DIRECT and not method_enabled(payment_method, settings):
			if payment_method in ("MTN Mobile Money", "Orange Money"):
				frappe.throw(_("{0} payments are not enabled.").format(_(payment_method)))
			frappe.throw(_("{0} is not a mobile money payment method.").format(payment_method))

	if gateway == SASPAY:
		if payment_method not in ("MTN Mobile Money", "Orange Money"):
			frappe.throw(_("{0} is not a mobile money payment method.").format(payment_method))
		return SasPayProvider(settings, payment_method)
	if payment_method == "MTN Mobile Money":
		return MTNMoMoProvider(settings)
	if payment_method == "Orange Money":
		return OrangeMoneyProvider(settings)
	frappe.throw(_("{0} is not a mobile money payment method.").format(payment_method))


def get_saspay(settings=None):
	"""SasPay client for payouts; throws if SasPay is not set up."""
	from ednix_transport.payments.providers.saspay import SasPayProvider

	settings = settings or get_settings()
	if not cint(settings.get("enable_saspay")):
		frappe.throw(_("SasPay is not enabled in Mobile Money Settings."))
	return SasPayProvider(settings)
