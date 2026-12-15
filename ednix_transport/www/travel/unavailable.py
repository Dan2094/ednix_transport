"""The website's own "not available" page.

Shown by ``ednix_transport.website.renderer`` for unknown /travel addresses and when a
page fails, so customers never see Frappe's error screen."""

import frappe
from frappe import _

from ednix_transport.website.context import build_context

KINDS = {"trip": 410, "page": 404, "error": 500}


def get_context(context):
	flags = frappe.flags.ednix_unavailable or {}
	kind = flags.get("kind") if flags.get("kind") in KINDS else "trip"
	titles = {"trip": _("No available trip"), "page": _("Page not found"), "error": _("Something went wrong")}
	build_context(context, "unavailable", titles[kind])
	context.unavailable_kind = kind
	context.unavailable_info = flags.get("info") or {}
	context.http_status_code = KINDS[kind] if flags else 200
	return context
