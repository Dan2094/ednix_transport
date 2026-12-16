"""Shared context for the public booking website (/travel).

Everything a page shows comes from the live back-end records on every request
(schedules, seats, fares, agencies, settings), so the site never needs a
separate sync: change a fare or a timetable in the desk and the next page view
shows it.
"""

import json
import os
import re

import frappe
from frappe import _
from frappe.utils import cint, escape_html, now_datetime

from ednix_transport.ticketing.verification import is_staff
from ednix_transport.website.data import round_trip_config, upcoming_trip_dates
from ednix_transport.website.favicon import brand_favicon
from ednix_transport.website.i18n import js_strings
from ednix_transport.website.language import website_language

WEBSITE_ROUTE = "travel"
SUPPORTED_LANGUAGES = (("fr", "Français"), ("en", "English"))
BRAND_ICONS = "/assets/ednix_transport/images/brands"
WHATSAPP_ICON = f"{BRAND_ICONS}/whatsapp.png"
HEX_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _colour(value: str | None, fallback: str) -> str:
	return value if value and HEX_COLOUR.match(value) else fallback


def apply_default_language():
	"""Use the language the visitor picked (see ``website_language``)."""
	frappe.local.lang = website_language()


def get_brand() -> frappe._dict:
	settings = frappe.get_cached_doc("Transport Settings")
	company = None
	if settings.default_transport_company:
		company = frappe.get_cached_doc("Transport Company", settings.default_transport_company)
	elif name := frappe.db.get_value("Transport Company", {"enabled": 1}, "name"):
		company = frappe.get_cached_doc("Transport Company", name)

	return _escape_all(
		name=settings.website_title or (company.company_name if company else _("Intercity Travel")),
		tagline=settings.website_tagline or _("Comfortable intercity trips, booked in two minutes."),
		logo=company.logo if company else None,
		phone=settings.website_phone or (company.phone if company else None),
		whatsapp=settings.website_whatsapp or (company.whatsapp_number if company else None),
		email=settings.website_email or (company.email if company else None),
		legal_name=company.legal_name if company else None,
		hero_image=settings.website_hero_image,
		announcement=(settings.website_announcement or "").strip(),
		primary=_colour(settings.website_primary_color, "#0B6E4F"),
		accent=_colour(settings.website_accent_color, "#F2A900"),
		currency=(company.default_currency if company else None) or settings.default_currency or "XAF",
		company=company.company if company else settings.default_company,
	)


def _escape_all(**values) -> frappe._dict:
	"""Website Jinja does not auto-escape: escape every back-end value once, here."""
	return frappe._dict({k: escape_html(v) if isinstance(v, str) else v for k, v in values.items()})


def safe_json(value) -> str:
	"""JSON that can sit inside a <script> tag."""
	return (
		json.dumps(value, default=str).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
	)


def get_payment_options() -> list[dict]:
	options = []
	if frappe.db.exists("DocType", "Mobile Money Settings"):
		from ednix_transport.payments.providers import method_enabled

		mm = frappe.get_cached_doc("Mobile Money Settings")
		if method_enabled("MTN Mobile Money", mm):
			options.append(
				{
					"value": "mtn",
					"label": "MTN Mobile Money",
					"brand": "mtn",
					"icon": f"{BRAND_ICONS}/mtn-momo.png",
				}
			)
		if method_enabled("Orange Money", mm):
			options.append(
				{
					"value": "orange",
					"label": "Orange Money",
					"brand": "orange",
					"icon": f"{BRAND_ICONS}/orange-money.svg",
				}
			)
	return options


def whatsapp_link(number: str | None) -> str | None:
	digits = re.sub(r"\D", "", number or "")
	return f"https://wa.me/{digits}" if digits else None


def asset_version() -> str:
	"""Cache-busting token for the website CSS/JS: changes whenever either file is deployed."""
	public = frappe.get_app_path("ednix_transport", "public")
	stamps = []
	for rel in ("css/ednix_web.css", "js/ednix_web.js"):
		try:
			stamps.append(str(int(os.path.getmtime(os.path.join(public, rel)))))
		except OSError:
			stamps.append("0")
	return "-".join(stamps)


def id_formats_for_js() -> list[dict]:
	"""The ID document types, in order, with the number format the booking form checks."""
	from ednix_transport.booking.id_documents import ID_TYPES, get_formats

	formats = get_formats()
	return [
		{
			"type": id_type,
			"label": _(id_type),
			"pattern": formats[id_type]["pattern"],
			"hint": _(formats[id_type]["hint"]),
			"example": formats[id_type]["example"],
		}
		for id_type in ID_TYPES
	]


def build_context(context, page: str, title: str | None = None):
	"""Fills the context every website page needs. Raises 404 when the site is disabled."""
	settings = frappe.get_cached_doc("Transport Settings")
	if not cint(settings.website_enabled):
		raise frappe.DoesNotExistError

	apply_default_language()
	brand = get_brand()
	brand.favicon = brand_favicon(brand.logo)
	lang = frappe.local.lang if frappe.local.lang in dict(SUPPORTED_LANGUAGES) else "fr"

	context.no_cache = 1
	context.page = page
	context.brand = brand
	context.lang = lang
	context.languages = SUPPORTED_LANGUAGES
	context.base = f"/{WEBSITE_ROUTE}"
	context.title = f"{title} · {brand.name}" if title else brand.name
	context.whatsapp_url = whatsapp_link(brand.whatsapp)
	context.whatsapp_icon = WHATSAPP_ICON
	context.payment_options = get_payment_options()
	context.round_trip = round_trip_config()
	context.csrf_token = frappe.sessions.get_csrf_token() if frappe.session.user != "Guest" else ""
	context.asset_version = asset_version()
	context.year = frappe.utils.nowdate()[:4]
	context.nav = [
		{"route": f"/{WEBSITE_ROUTE}", "label": _("Book a trip"), "key": "home"},
		{"route": f"/{WEBSITE_ROUTE}/my-booking", "label": _("My booking"), "key": "my-booking"},
		{"route": f"/{WEBSITE_ROUTE}/agencies", "label": _("Agencies"), "key": "agencies"},
		{"route": f"/{WEBSITE_ROUTE}/help", "label": _("Help centre"), "key": "help"},
	]
	if is_staff():
		context.nav.append({"route": f"/{WEBSITE_ROUTE}/scan", "label": _("Scan tickets"), "key": "scan"})
	context.js_config = safe_json(
		{
			"base": f"/{WEBSITE_ROUTE}",
			"now": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
			"lang": lang,
			"currency": brand.currency,
			"csrf": context.csrf_token,
			"payment_options": context.payment_options,
			"whatsapp_icon": WHATSAPP_ICON,
			"round_trip": round_trip_config(),
			"id_formats": id_formats_for_js(),
			"trip_dates": upcoming_trip_dates(),
			"i18n": js_strings(),
		}
	)
	return context


def return_params(args, outbound_date: str | None = None) -> tuple[str, str]:
	"""("round" | "oneway", "open" | "YYYY-MM-DD" | "") from the ``trip`` and ``ret`` query args."""
	from frappe.utils import getdate

	config = round_trip_config()
	if (args.get("trip") or "") != "round" or not config["enabled"]:
		return "oneway", ""
	ret = (args.get("ret") or "").strip().lower()
	if ret == "open":
		return ("round", "open") if config["allow_open"] else ("round", "")
	try:
		day = getdate(ret) if ret else None
	except Exception:
		day = None
	if day and outbound_date and day < getdate(outbound_date):
		day = getdate(outbound_date)
	return "round", str(day) if day else ""
