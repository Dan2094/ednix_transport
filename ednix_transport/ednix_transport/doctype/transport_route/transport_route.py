import frappe
from frappe import _
from frappe.model.document import Document


class TransportRoute(Document):
	def validate(self):
		if self.origin_terminal == self.destination_terminal:
			frappe.throw(_("Origin Terminal and Destination Terminal cannot be the same."))
		if (self.estimated_duration_minutes or 0) <= 0:
			frappe.throw(_("Estimated Duration must be greater than 0 minutes."))
		self.validate_segments()

	def validate_segments(self):
		seen_sequences = set()
		for seg in self.segments:
			if seg.sequence in seen_sequences:
				frappe.throw(_("Row {0}: duplicate stop sequence {1}.").format(seg.idx, seg.sequence))
			seen_sequences.add(seg.sequence)
			if seg.terminal in (self.origin_terminal, self.destination_terminal):
				frappe.throw(
					_(
						"Row {0}: intermediate stop cannot be the route's origin or destination terminal."
					).format(seg.idx)
				)
		self.segments.sort(key=lambda s: s.sequence)
		for idx, seg in enumerate(self.segments, start=1):
			seg.idx = idx
		if self.segments and self.route_type == "Direct":
			self.route_type = "Via Stops"
