from frappe.model.document import Document

from ednix_transport.accounting.account_validation import validate_accounting_settings_doc


class TransportAccountingSettings(Document):
	def validate(self):
		validate_accounting_settings_doc(self)
