"""The website's FR/EN choice, applied to every request for the public site.

Kept in its own small module, used as the ``before_request`` hook: this hook runs for
every request (desk included), so it must never fail one. It depends only on frappe, and
a worker that has not restarted after an update still imports it fresh from disk.
"""

import frappe

SUPPORTED = ("fr", "en")
# Requests that belong to the public website: its pages and the APIs its script calls.
WEBSITE_PATHS = (
	"/api/method/ednix_transport.api.public.",
	"/api/method/ednix_transport.api.website.",
	"/api/method/ednix_transport.api.payments.",
	"/api/method/ednix_transport.api.cancellations.",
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


def is_website_path(path: str | None) -> bool:
	path = path or ""
	return path == "/travel" or path.startswith(("/travel/", *WEBSITE_PATHS))


def set_website_language():
	"""before_request hook: website pages and their API calls use the visitor's choice.
	Other requests are left alone, and an error here only means Frappe's own choice stays."""
	request = getattr(frappe.local, "request", None)
	if request is None or not is_website_path(request.path):
		return
	try:
		frappe.local.lang = website_language()
	except Exception:
		frappe.log_error(title="Website language could not be applied")
