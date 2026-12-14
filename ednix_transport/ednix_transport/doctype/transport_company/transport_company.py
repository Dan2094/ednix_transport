import frappe
from frappe import _
from frappe.model.document import Document


class TransportCompany(Document):
	def validate(self):
		if self.default_branch:
			branch_tc = frappe.db.get_value("Transport Branch", self.default_branch, "transport_company")
			if branch_tc and branch_tc != self.name:
				frappe.throw(
					_("Default Branch {0} belongs to another Transport Company.").format(self.default_branch)
				)
