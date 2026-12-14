import frappe
from frappe import _
from frappe.utils import cint

from ednix_transport.website import data
from ednix_transport.website.context import build_context, safe_json


def get_context(context):
	name = (frappe.form_dict.get("schedule") or "").strip()
	trip = data.get_public_schedule(name) if name else None
	title = _("{0} → {1}").format(trip["from_city"], trip["to_city"]) if trip else _("Trip not available")
	build_context(context, "book", title)
	policy = data.get_policy()
	pax = min(max(cint(frappe.form_dict.get("pax")) or 1, 1), policy["max_seats"])
	context.trip = trip
	context.policy = policy
	context.booking_json = safe_json({"trip": trip, "pax": pax, "policy": policy})
	return context
