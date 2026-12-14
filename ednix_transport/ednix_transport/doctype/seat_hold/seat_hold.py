import frappe
from frappe.model.document import Document


class SeatHold(Document):
	pass


def on_doctype_update():
	frappe.db.add_index("Seat Hold", ["status", "expires_at"])
	frappe.db.add_index("Seat Hold", ["schedule", "hold_token_hash"])
