from frappe import _
from frappe.model.document import Document

from ednix_transport.booking.id_documents import validate_id_document


class TransportHostess(Document):
	"""Cabin hostess. Only VIP trips (travel class marked VIP) carry one."""

	def validate(self):
		self.full_name = (self.full_name or "").strip()
		self.identification_type, self.identification_number = validate_id_document(
			self.identification_type,
			self.identification_number,
			_("Hostess {0}").format(self.full_name or self.name or ""),
		)
