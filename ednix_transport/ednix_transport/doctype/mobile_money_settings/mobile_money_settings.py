import frappe
from frappe import _
from frappe.model.document import Document

from ednix_transport.payments.phone import local_msisdn


class MobileMoneySettings(Document):
	def validate(self):
		if self.callback_base_url:
			from ednix_transport.payments.providers import site_origin

			entered = self.callback_base_url.strip().rstrip("/")
			self.callback_base_url = site_origin(entered)
			if self.callback_base_url != entered:
				frappe.msgprint(
					_("Public Site URL is the site's address only: {0} was changed to {1}.").format(
						entered, self.callback_base_url
					),
					indicator="orange",
					alert=True,
				)
			if not self.callback_base_url.startswith("https://"):
				frappe.throw(
					_("Public Site URL must start with https:// (providers will not call plain HTTP).")
				)
		if (self.payment_timeout_minutes or 0) <= 0:
			self.payment_timeout_minutes = 10
		if self.enable_mtn:
			if not self.mtn_api_user or not self.mtn_base_url or not self.mtn_target_environment:
				frappe.throw(_("MTN: API User, API Base URL and X-Target-Environment are required."))
			if self.mtn_environment == "Production" and self.mtn_target_environment == "sandbox":
				frappe.throw(_("MTN: set the production X-Target-Environment given by MTN."))
		if self.enable_orange:
			if not self.orange_username or not self.orange_channel_msisdn:
				frappe.throw(_("Orange Money: Username and Merchant MSISDN are required."))
			self.orange_channel_msisdn = local_msisdn(self.orange_channel_msisdn)
		self.validate_saspay()

	def validate_saspay(self):
		from frappe.utils import get_url

		from ednix_transport.payments.providers import site_origin

		self.saspay_webhook_url = f"{site_origin(self.callback_base_url or get_url())}/api/method/ednix_transport.api.payments.saspay_webhook"
		if not self.enable_saspay:
			return
		if not self.get_password("saspay_secret_key", raise_exception=False):
			frappe.throw(_("SasPay: the Secret API Key is required."))
		if not self.saspay_default_email:
			frappe.throw(_("SasPay: the Default Customer Email is required."))
		if not (self.saspay_route_mtn or self.saspay_route_orange):
			frappe.throw(_("SasPay: choose at least one method to send through SasPay."))
		if self.saspay_environment == "Live" and not self.get_password(
			"saspay_webhook_secret", raise_exception=False
		):
			frappe.msgprint(
				_(
					"SasPay: no webhook signing secret. Payments are still confirmed by polling, but more slowly."
				),
				indicator="orange",
				alert=True,
			)

	def on_update(self):
		# Credentials may have changed: drop cached OAuth tokens.
		frappe.cache.delete_keys("ednix_transport:mtn_token:")
		frappe.cache.delete_keys("ednix_transport:orange_token:")
