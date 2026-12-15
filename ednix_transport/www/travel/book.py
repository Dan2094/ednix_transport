import frappe
from frappe import _
from frappe.utils import cint

from ednix_transport.booking.seat_locking import TripUnavailableError
from ednix_transport.website import data, terms
from ednix_transport.website.context import build_context, return_params, safe_json


def get_context(context):
	name = (frappe.form_dict.get("schedule") or "").strip()
	trip = data.get_public_schedule(name) if name else None
	if not trip:
		# The website renderer turns this into the "no available trip" page (HTTP 410),
		# with the next departures on the same route.
		raise TripUnavailableError(_("This trip is no longer available."))
	build_context(context, "book", _("{0} → {1}").format(trip["from_city"], trip["to_city"]))
	policy = data.get_policy()
	pax = min(max(cint(frappe.form_dict.get("pax")) or 1, 1), policy["max_seats"])
	context.trip = trip
	context.policy = policy
	trip_type, ret = return_params(frappe.form_dict, trip["date"])
	context.round_trip_selected = trip_type == "round"
	context.policies = terms.booking_policies()
	context.terms_required = terms.terms_required()
	context.booking_json = safe_json(
		{
			"trip": trip,
			"pax": pax,
			"policy": policy,
			"trip_type": trip_type,
			"ret": ret,
			"open_return_prices": data.open_return_prices(trip["name"])
			if context.round_trip["allow_open"]
			else {},
		}
	)
	return context
