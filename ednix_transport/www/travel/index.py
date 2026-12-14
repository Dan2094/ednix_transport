import frappe
from frappe import _
from frappe.utils import nowdate

from ednix_transport.website import data
from ednix_transport.website.context import build_context


def get_context(context):
	build_context(context, "home")
	context.meta_description = _(
		"Book intercity bus tickets online: choose your seat, pay with Mobile Money and travel with an e-ticket."
	)
	context.cities = data.list_cities()
	context.routes = data.popular_routes()
	context.policy = data.get_policy()
	context.faq = data.get_faq(context.lang)[:4]
	context.agency_count = len(data.list_agencies())
	context.search_values = frappe._dict(date=nowdate(), pax=1)
	return context
