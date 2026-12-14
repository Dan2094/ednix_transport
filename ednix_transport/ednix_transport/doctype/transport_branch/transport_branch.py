import frappe
from frappe import _
from frappe.model.document import Document


class TransportBranch(Document):
	def validate(self):
		tc_company = frappe.db.get_value("Transport Company", self.transport_company, "company")
		if tc_company and tc_company != self.company:
			frappe.throw(
				_("Transport Company {0} belongs to company {1}, not {2}.").format(
					self.transport_company, tc_company, self.company
				)
			)

		cc_company = frappe.db.get_value(
			"Cost Center", self.cost_center, ["company", "is_group"], as_dict=True
		)
		if not cc_company or cc_company.company != self.company:
			frappe.throw(
				_("Cost Center {0} does not belong to company {1}.").format(self.cost_center, self.company)
			)
		if cc_company.is_group:
			frappe.throw(
				_("Cost Center {0} is a group. Select a non-group cost center.").format(self.cost_center)
			)

		if self.cash_account:
			from ednix_transport.accounting.account_validation import check_account

			check_account(
				self.cash_account, self.company, expected_root_type="Asset", expected_account_type="Cash"
			)
