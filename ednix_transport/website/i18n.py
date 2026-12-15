"""Translations for the website's JavaScript.

The strings are read from ``public/js/ednix_web.js`` (every ``t("...")`` call), so
adding text to the script is enough: translate it in ``translations/fr.csv`` and it
reaches the browser already translated, in the visitor's language.
"""

import os
import re

import frappe

# Kept importable from here for existing callers.
from ednix_transport.website.language import set_website_language, website_language  # noqa: F401

JS_FILE = ("public", "js", "ednix_web.js")
CALL = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)\"""")
# Strings passed to t() through a variable.
EXTRA = (
	"Awaiting payment",
	"Confirmed",
	"Partly cancelled",
	"Cancelled",
	"Expired",
	"Completed",
	"National ID (CNI)",
	"Passport",
	"Driver License",
	"Other",
	"CNI Receipt (Récépissé)",
	"Residence Permit",
	"Birth Certificate (under 18)",
)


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
