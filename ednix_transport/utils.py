import frappe

TRANSPORT_ROLES = {
	"System Manager",
	"Transport Administrator",
	"Transport Manager",
	"Booking Manager",
	"Booking Agent",
	"Ticketing Officer",
	"Fleet Manager",
	"Transport Accountant",
	"Transport Finance Manager",
	"Transport Auditor",
}


def check_app_permission() -> bool:
	"""Shows Ednix Transport on the /apps screen only to users with a transport role."""
	if frappe.session.user == "Administrator":
		return True
	return bool(TRANSPORT_ROLES.intersection(frappe.get_roles()))
