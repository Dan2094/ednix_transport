import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils.nestedset import get_root_of

from ednix_transport.accounting.price_list import setup_ticket_price_lists

CUSTOM_FIELDS = {
	"Sales Invoice": [
		{
			"fieldname": "custom_ednix_transport_section",
			"label": "Ednix Transport",
			"fieldtype": "Section Break",
			"insert_after": "remarks",
			"collapsible": 1,
		},
		{
			"fieldname": "custom_transport_booking",
			"label": "Transport Booking",
			"fieldtype": "Link",
			"options": "Transport Booking",
			"insert_after": "custom_ednix_transport_section",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
		{
			"fieldname": "custom_transport_ticket",
			"label": "Transport Ticket",
			"fieldtype": "Link",
			"options": "Transport Ticket",
			"insert_after": "custom_transport_booking",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
		{
			"fieldname": "custom_transport_schedule",
			"label": "Transport Schedule",
			"fieldtype": "Link",
			"options": "Transport Schedule",
			"insert_after": "custom_transport_ticket",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
		{
			"fieldname": "custom_transport_route",
			"label": "Transport Route",
			"fieldtype": "Link",
			"options": "Transport Route",
			"insert_after": "custom_transport_schedule",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "custom_transport_bus",
			"label": "Transport Bus",
			"fieldtype": "Link",
			"options": "Transport Bus",
			"insert_after": "custom_transport_route",
			"read_only": 1,
			"no_copy": 1,
		},
	],
	"Sales Invoice Item": [
		{
			"fieldname": "custom_transport_ticket",
			"label": "Transport Ticket",
			"fieldtype": "Link",
			"options": "Transport Ticket",
			"insert_after": "description",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "custom_seat_number",
			"label": "Seat Number",
			"fieldtype": "Data",
			"insert_after": "custom_transport_ticket",
			"read_only": 1,
			"no_copy": 1,
		},
	],
	"Payment Entry": [
		{
			"fieldname": "custom_transport_booking",
			"label": "Transport Booking",
			"fieldtype": "Link",
			"options": "Transport Booking",
			"insert_after": "reference_date",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
		{
			"fieldname": "custom_payment_transaction",
			"label": "Transport Payment Transaction",
			"fieldtype": "Link",
			"options": "Transport Payment Transaction",
			"insert_after": "custom_transport_booking",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
		{
			"fieldname": "custom_transport_refund",
			"label": "Transport Refund",
			"fieldtype": "Link",
			"options": "Transport Refund",
			"insert_after": "custom_payment_transaction",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		},
	],
}

# Default refund policy, applied once (when the cancellation settings were never saved).
DEFAULT_CANCELLATION_POLICY = [
	{"hours_before_departure": 48, "refund_percent": 90},
	{"hours_before_departure": 24, "refund_percent": 75},
	{"hours_before_departure": 2, "refund_percent": 50},
]

ROLES = [
	{"role_name": "Transport Administrator", "desk_access": 1},
	{"role_name": "Transport Manager", "desk_access": 1},
	{"role_name": "Booking Manager", "desk_access": 1},
	{"role_name": "Booking Agent", "desk_access": 1},
	{"role_name": "Ticketing Officer", "desk_access": 1},
	{"role_name": "Fleet Manager", "desk_access": 1},
	{"role_name": "Transport Accountant", "desk_access": 1},
	{"role_name": "Transport Finance Manager", "desk_access": 1},
	{"role_name": "Transport Auditor", "desk_access": 1},
	{"role_name": "Transport Customer", "desk_access": 0},
]

MODES_OF_PAYMENT = [
	{"mode_of_payment": "MTN Mobile Money", "type": "Phone"},
	{"mode_of_payment": "Orange Money", "type": "Phone"},
	{"mode_of_payment": "Agency Cash", "type": "Cash"},
	{"mode_of_payment": "Bank Transfer", "type": "Bank"},
	{"mode_of_payment": "Bank Card", "type": "Bank"},
]


def after_install():
	setup_custom_fields()
	setup_roles()
	setup_modes_of_payment()
	setup_default_items()
	setup_default_settings()
	setup_cancellation_defaults()
	setup_website_defaults()
	setup_round_trip_defaults()
	setup_terms_defaults()
	setup_ticket_price_lists()
	frappe.db.commit()


def after_migrate():
	setup_custom_fields()
	setup_roles()
	setup_modes_of_payment()
	setup_default_items()
	setup_cancellation_defaults()
	setup_website_defaults()
	setup_round_trip_defaults()
	setup_terms_defaults()
	fix_public_site_url()
	setup_ticket_price_lists()
	sync_workspace()


def sync_workspace():
	"""Re-imports the module workspace on every migrate.

	Frappe skips a changed workspace file whose 'modified' date is not newer than the
	copy in the database, which would leave new menu entries out of the sidebar.
	"""
	from frappe.modules.import_file import import_file_by_path

	path = frappe.get_app_path(
		"ednix_transport", "ednix_transport", "workspace", "ednix_transport", "ednix_transport.json"
	)
	import_file_by_path(path, force=True)
	frappe.clear_cache()


def setup_cancellation_defaults():
	configured = frappe.db.sql(
		"SELECT 1 FROM `tabSingles` WHERE doctype = 'Transport Settings' AND field = 'cancellation_cutoff_hours'"
	)
	if configured:
		return
	settings = frappe.get_single("Transport Settings")
	settings.allow_customer_cancellation = 1
	settings.cancellation_cutoff_hours = 2
	if not settings.cancellation_policy:
		for rule in DEFAULT_CANCELLATION_POLICY:
			settings.append("cancellation_policy", rule)
	settings.save(ignore_permissions=True)


WEBSITE_DEFAULTS = {
	"website_enabled": 1,
	"website_primary_color": "#0B6E4F",
	"website_accent_color": "#F2A900",
}


def setup_website_defaults():
	"""Seeds the customer website settings once.

	Sites that existed before the website section was added get its fields stored as empty/0 the next
	time the settings are saved, so an unset primary colour (always filled by the form) marks the
	section as never configured.
	"""
	if frappe.db.get_single_value("Transport Settings", "website_primary_color"):
		return
	for field, value in WEBSITE_DEFAULTS.items():
		frappe.db.set_single_value("Transport Settings", field, value)


def setup_terms_defaults():
	"""Checkout asks for the terms to be accepted unless an administrator turned it off."""
	stored = frappe.db.sql(
		"SELECT 1 FROM `tabSingles` WHERE doctype = 'Transport Settings' AND field = 'require_terms_acceptance'"
	)
	if not stored:
		frappe.db.set_single_value("Transport Settings", "require_terms_acceptance", 1)


def fix_public_site_url():
	"""Public Site URL must be the bare site address: a path such as /travel broke the
	callback, return and SasPay webhook URLs built from it."""
	from ednix_transport.payments.providers import site_origin

	if not frappe.db.exists("DocType", "Mobile Money Settings"):
		return
	stored = frappe.db.get_single_value("Mobile Money Settings", "callback_base_url")
	if stored and site_origin(stored) != stored:
		frappe.db.set_single_value("Mobile Money Settings", "callback_base_url", site_origin(stored))
	if frappe.get_meta("Mobile Money Settings").has_field("saspay_webhook_url"):
		frappe.db.set_single_value(
			"Mobile Money Settings",
			"saspay_webhook_url",
			f"{site_origin(stored or None)}/api/method/ednix_transport.api.payments.saspay_webhook",
		)


ROUND_TRIP_DEFAULTS = {
	"enable_round_trips": 1,
	"allow_open_returns": 1,
	"round_trip_discount_percent": 0,
	"return_booking_cutoff_hours": 12,
	"open_return_validity_days": 90,
}


def setup_round_trip_defaults():
	"""Seeds the round-trip settings once; an unset cutoff marks the section as never configured."""
	if frappe.db.get_single_value("Transport Settings", "return_booking_cutoff_hours"):
		return
	for field, value in ROUND_TRIP_DEFAULTS.items():
		frappe.db.set_single_value("Transport Settings", field, value)


def setup_custom_fields():
	create_custom_fields(CUSTOM_FIELDS, update=True)


def setup_roles():
	for role_def in ROLES:
		if not frappe.db.exists("Role", role_def["role_name"]):
			doc = frappe.new_doc("Role")
			doc.role_name = role_def["role_name"]
			doc.desk_access = role_def["desk_access"]
			doc.insert(ignore_permissions=True)


def setup_modes_of_payment():
	mop_types = frappe.get_meta("Mode of Payment").get_field("type").options.split("\n")
	for mop in MODES_OF_PAYMENT:
		if frappe.db.exists("Mode of Payment", mop["mode_of_payment"]):
			continue
		doc = frappe.new_doc("Mode of Payment")
		doc.mode_of_payment = mop["mode_of_payment"]
		doc.type = mop["type"] if mop["type"] in mop_types else "Bank"
		doc.enabled = 1
		doc.insert(ignore_permissions=True)


def setup_default_items():
	if not frappe.db.exists("Item Group", "Transport Services"):
		ig = frappe.new_doc("Item Group")
		ig.item_group_name = "Transport Services"
		ig.parent_item_group = get_root_of("Item Group")
		ig.is_group = 0
		ig.insert(ignore_permissions=True)

	if not frappe.db.exists("Item", "BUS-TICKET"):
		uom = "Nos" if frappe.db.exists("UOM", "Nos") else "Unit"
		if not frappe.db.exists("UOM", uom):
			frappe.get_doc({"doctype": "UOM", "uom_name": uom, "must_be_whole_number": 1}).insert(
				ignore_permissions=True
			)
		item = frappe.new_doc("Item")
		item.item_code = "BUS-TICKET"
		item.item_name = "Intercity Bus Ticket"
		item.item_group = "Transport Services"
		item.stock_uom = uom
		item.is_stock_item = 0
		item.is_sales_item = 1
		item.is_purchase_item = 0
		item.include_item_in_manufacturing = 0
		item.insert(ignore_permissions=True)


def setup_default_settings():
	settings = frappe.get_single("Transport Settings")
	if not settings.default_seat_hold_minutes:
		settings.default_seat_hold_minutes = 10
	if not settings.default_booking_expiry_minutes:
		settings.default_booking_expiry_minutes = 30
	if not settings.max_seats_per_booking:
		settings.max_seats_per_booking = 10
	if not settings.default_currency and frappe.db.exists("Currency", "XAF"):
		settings.default_currency = "XAF"
	if not settings.default_language:
		settings.default_language = "fr"
	settings.enable_guest_checkout = 1
	settings.require_payment_before_ticket_issue = 1
	settings.save(ignore_permissions=True)
