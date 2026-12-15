"""Ticket scanner: reads a ticket's QR code with the device's camera, or from a photo, and
opens its verification page. Works on any phone, tablet or computer with a browser.

Anyone may scan (a passenger can check a ticket); only signed-in transport staff can confirm
boarding, and only they can look a ticket up by its number when the QR code is damaged."""

from frappe import _

from ednix_transport.ticketing.verification import is_staff
from ednix_transport.website.context import build_context

no_cache = 1


def get_context(context):
	build_context(context, "scan", _("Scan a ticket"))
	context.staff = is_staff()
	return context
