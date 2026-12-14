"""JSON endpoints used by the booking website's live views (guest, rate-limited)."""

import frappe
from frappe.rate_limiter import rate_limit

from ednix_transport.api.payments import _get_booking_for_customer, _ok
from ednix_transport.website import data


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def search(from_city: str | None = None, to_city: str | None = None, date: str | None = None):
	return _ok(data.search_schedules(from_city, to_city, date))


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def cities():
	return _ok(data.list_cities())


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=30, seconds=60)
def booking_details(booking_reference: str, customer_phone: str):
	booking = _get_booking_for_customer(booking_reference, customer_phone)
	return _ok(data.get_booking_details(booking))
