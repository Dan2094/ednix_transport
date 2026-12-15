from frappe.model.document import Document


class TransportHostess(Document):
	"""Cabin hostess. Only VIP trips (travel class marked VIP) carry one."""

	def validate(self):
		self.full_name = (self.full_name or "").strip()
		self.identification_number = (self.identification_number or "").strip().upper()
