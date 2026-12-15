# Copyright (c) 2026, Daniel Corporation Solutions and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class TransportSettings(Document):
	def validate(self):
		if flt(self.cancellation_cutoff_hours) < 0:
			frappe.throw(_("The online cancellation cutoff cannot be negative."))
		seen = set()
		for rule in self.cancellation_policy or []:
			if flt(rule.hours_before_departure) < 0:
				frappe.throw(_("Row {0}: hours before departure cannot be negative.").format(rule.idx))
			if not 0 <= flt(rule.refund_percent) <= 100:
				frappe.throw(_("Row {0}: refund % must be between 0 and 100.").format(rule.idx))
			if flt(rule.hours_before_departure) in seen:
				frappe.throw(
					_("Row {0}: another rule already uses {1} hours.").format(
						rule.idx, rule.hours_before_departure
					)
				)
			seen.add(flt(rule.hours_before_departure))
		self.validate_id_formats()

	def validate_id_formats(self):
		from ednix_transport.booking.id_documents import validate_id_pattern

		seen = set()
		for row in self.get("id_number_formats") or []:
			validate_id_pattern(row.pattern)
			if row.id_type in seen:
				frappe.throw(_("Row {0}: {1} already has a number format.").format(row.idx, _(row.id_type)))
			seen.add(row.id_type)

	def on_update(self):
		self.sync_home_page()
		frappe.cache.delete_keys("ednix_transport:website:")

	def sync_home_page(self):
		"""Points Website Settings > Home Page at the booking site, or back to the default."""
		from ednix_transport.website.context import WEBSITE_ROUTE

		current = frappe.db.get_single_value("Website Settings", "home_page")
		wanted = WEBSITE_ROUTE if self.website_enabled and self.use_website_as_home_page else None
		if wanted and current != wanted:
			frappe.db.set_single_value("Website Settings", "home_page", wanted)
		elif not wanted and current == WEBSITE_ROUTE:
			frappe.db.set_single_value("Website Settings", "home_page", None)
		else:
			return
		frappe.clear_cache()
