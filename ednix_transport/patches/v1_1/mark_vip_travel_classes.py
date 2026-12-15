import frappe


def execute():
	"""Travel classes named "VIP" become VIP classes, so their trips show the Hostess field."""
	frappe.reload_doc("ednix_transport", "doctype", "travel_class")
	frappe.reload_doc("ednix_transport", "doctype", "transport_schedule")
	vip = frappe.get_all("Travel Class", filters={"class_name": ["like", "%vip%"]}, pluck="name")
	for name in vip:
		frappe.db.set_value("Travel Class", name, "is_vip", 1, update_modified=False)
	if vip:
		frappe.db.sql(
			"""UPDATE `tabTransport Schedule` SET is_vip = 1
			WHERE travel_class IN %(vip)s""",
			{"vip": tuple(vip)},
		)
