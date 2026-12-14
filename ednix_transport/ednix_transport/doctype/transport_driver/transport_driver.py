from frappe.model.document import Document


class TransportDriver(Document):
	def validate(self):
		self.full_name = (self.full_name or "").strip()
		self.driving_license_number = (self.driving_license_number or "").strip().upper()
