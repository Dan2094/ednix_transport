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
