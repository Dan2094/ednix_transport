"""Ticket verification page: what the QR code on a ticket opens.

/travel/verify?t=<ticket>&k=<secret>. See ednix_transport.ticketing.verification."""

import frappe
from frappe import _

from ednix_transport.ticketing.verification import ticket_details
from ednix_transport.website.context import build_context

no_cache = 1


def get_context(context):
	build_context(context, "verify", _("Ticket verification"))
	form = frappe.form_dict
	context.ticket_key = (form.get("k") or "").strip()[:200]
	context.v = ticket_details((form.get("t") or "").strip()[:140], context.ticket_key)
	context.from_scan = form.get("scan") == "1"
	return context
