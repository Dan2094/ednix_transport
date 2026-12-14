import frappe
from frappe import _
from frappe.utils import cint, getdate, nowdate

from ednix_transport.website import data
from ednix_transport.website.context import build_context, safe_json


def get_context(context):
	args = frappe.form_dict
	from_city = (args.get("from") or "").strip()
	to_city = (args.get("to") or "").strip()
	try:
		date = str(getdate(args.get("date") or nowdate()))
	except Exception:
		date = nowdate()
	pax = min(max(cint(args.get("pax")) or 1, 1), 10)

	title = _("{0} → {1}").format(from_city, to_city) if from_city and to_city else _("Find a trip")
	build_context(context, "search", title)
	context.cities = data.list_cities()
	context.search_values = frappe._dict({"from": from_city, "to": to_city, "date": date, "pax": pax})
	context.results_json = safe_json(
		{"pax": pax, **data.search_schedules(from_city or None, to_city or None, date)}
	)
	return context
