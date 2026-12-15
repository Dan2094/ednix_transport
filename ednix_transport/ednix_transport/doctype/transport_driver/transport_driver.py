from frappe import _
from frappe.model.document import Document

from ednix_transport.booking.id_documents import validate_id_document


class TransportDriver(Document):
	def validate(self):
		self.full_name = (self.full_name or "").strip()
		self.driving_license_number = (self.driving_license_number or "").strip().upper()
		self.identification_type, self.identification_number = validate_id_document(
			self.identification_type,
			self.identification_number,
			_("Driver {0}").format(self.full_name or self.name or ""),
			required=False,
		)
