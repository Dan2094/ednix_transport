import frappe
from frappe.model.document import Document


class ScheduleSeatInventory(Document):
	pass


def on_doctype_update():
	"""Database-level guarantee that a seat exists only once per schedule."""
	frappe.db.add_unique(
		"Schedule Seat Inventory", ["schedule", "seat_number"], constraint_name="uniq_schedule_seat"
	)
	frappe.db.add_index("Schedule Seat Inventory", ["schedule", "status"])
