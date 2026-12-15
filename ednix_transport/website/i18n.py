"""Translations for the website's JavaScript.

The strings are read from ``public/js/ednix_web.js`` (every ``t("...")`` call), so
adding text to the script is enough: translate it in ``translations/fr.csv`` and it
reaches the browser already translated, in the visitor's language.
"""

import os
import re

import frappe

JS_FILE = ("public", "js", "ednix_web.js")
SUPPORTED = ("fr", "en")
# Requests that belong to the public website: its pages and the APIs its script calls.
WEBSITE_PATHS = (
	"/api/method/ednix_transport.api.public.",
	"/api/method/ednix_transport.api.website.",
	"/api/method/ednix_transport.api.payments.",
	"/api/method/ednix_transport.api.cancellations.",
)
CALL = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)\"""")
# Strings passed to t() through a variable.
EXTRA = (
	"Awaiting payment",
	"Confirmed",
	"Partly cancelled",
	"Cancelled",
	"Expired",
	"Completed",
)


def _supported(code: str | None) -> str | None:
	code = (code or "").strip().lower().replace("_", "-")
	if code in SUPPORTED:
		return code
	parent = code.split("-")[0]
	return parent if parent in SUPPORTED else None


def website_language() -> str:
	"""The language the visitor picked on the website: ?_lang=, then the language
	switch's cookie, then the company default. Applies to everyone, signed in or not:
	Frappe itself ignores the cookie for signed-in users, which made the switch look
	broken for staff and customers with an account."""
	request = getattr(frappe.local, "request", None)
	chosen = _supported(frappe.form_dict.get("_lang"))
	if not chosen and request is not None:
		chosen = _supported(request.cookies.get("preferred_language"))
	if not chosen:
		chosen = _supported(frappe.db.get_single_value("Transport Settings", "default_language")) or "fr"
	return chosen


def set_website_language():
	"""before_request hook: website pages and their API calls use the visitor's choice."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return
	path = request.path
	if path == "/travel" or path.startswith(("/travel/", *WEBSITE_PATHS)):
		frappe.local.lang = website_language()


def _source_strings() -> list[str]:
	path = frappe.get_app_path("ednix_transport", *JS_FILE)
	with open(path, encoding="utf-8") as fh:
		found = CALL.findall(fh.read())
	strings = {s.encode().decode("unicode_escape") if "\\" in s else s for s in found}
	strings.update(EXTRA)
	return sorted(strings)


def js_strings() -> dict[str, str]:
	"""{source: translation} for the current language, cached per script version."""
	lang = frappe.local.lang or "en"
	path = frappe.get_app_path("ednix_transport", *JS_FILE)
	key = f"ednix_transport:website:i18n:{lang}:{int(os.path.getmtime(path))}"
	cached = frappe.cache.get_value(key)
	if cached:
		return cached
	translated = {s: frappe._(s) for s in _source_strings()}
	result = {s: v for s, v in translated.items() if v != s}
	frappe.cache.set_value(key, result, expires_in_sec=86400)
	return result
