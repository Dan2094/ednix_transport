from frappe import _

from ednix_transport.website import data
from ednix_transport.website.context import build_context, safe_json


def get_context(context):
	build_context(context, "agencies", _("Agencies"))
	context.meta_description = _("Addresses, phone numbers and opening hours of our agencies.")
	agencies = data.list_agencies()
	context.agencies_json = safe_json(agencies)
	context.agency_cities = sorted({a["city"] for a in agencies if a["city"]})
	return context
