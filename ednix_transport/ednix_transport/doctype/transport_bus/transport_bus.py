import frappe
from frappe import _
from frappe.model.document import Document


class TransportBus(Document):
	def validate(self):
		self.registration_number = (self.registration_number or "").strip().upper()
		if self.seat_configuration:
			cfg = frappe.db.get_value(
				"Bus Seat Configuration",
				self.seat_configuration,
				["total_seats", "bus_type", "active"],
				as_dict=True,
			)
			if not cfg or not cfg.total_seats or cfg.total_seats <= 0:
				frappe.throw(_("Selected Seat Configuration has no sellable seats."))
			if not cfg.active:
				frappe.throw(_("Seat Configuration {0} is not active.").format(self.seat_configuration))
			if cfg.bus_type != self.bus_type:
				frappe.throw(
					_("Seat Configuration {0} is defined for Bus Type {1}, not {2}.").format(
						self.seat_configuration, cfg.bus_type, self.bus_type
					)
				)
			self.capacity = cfg.total_seats

		if self.default_branch:
			branch_company = frappe.db.get_value("Transport Branch", self.default_branch, "company")
			if branch_company != self.company:
				frappe.throw(
					_("Branch {0} does not belong to company {1}.").format(self.default_branch, self.company)
				)
