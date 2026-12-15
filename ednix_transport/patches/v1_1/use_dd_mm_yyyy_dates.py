import frappe


def execute():
	"""Show dates as dd-mm-yyyy in the desk, prints and emails (once; it can be changed
	afterwards in System Settings)."""
	if frappe.db.get_single_value("System Settings", "date_format") != "dd-mm-yyyy":
		frappe.db.set_single_value("System Settings", "date_format", "dd-mm-yyyy")
		frappe.clear_cache()
