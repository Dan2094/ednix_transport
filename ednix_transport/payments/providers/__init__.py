import frappe
from frappe import _

from ednix_transport.payments.providers.base import PaymentProvider, ProviderError  # noqa: F401


def get_settings():
	return frappe.get_cached_doc("Mobile Money Settings")


def get_provider(payment_method: str) -> PaymentProvider:
	from ednix_transport.payments.providers.mtn_momo import MTNMoMoProvider
	from ednix_transport.payments.providers.orange_money import OrangeMoneyProvider

	settings = get_settings()
	if payment_method == "MTN Mobile Money":
		if not settings.enable_mtn:
			frappe.throw(_("MTN Mobile Money payments are not enabled."))
		return MTNMoMoProvider(settings)
	if payment_method == "Orange Money":
		if not settings.enable_orange:
			frappe.throw(_("Orange Money payments are not enabled."))
		return OrangeMoneyProvider(settings)
	frappe.throw(_("{0} is not a mobile money payment method.").format(payment_method))
