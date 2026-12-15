"""Key booking policies and terms and conditions shown at checkout and on /travel/terms.

The built-in texts are translated and filled from the live settings (company name, open
return validity, refund policy), so they stay true when the settings change. An operator can
replace them with their own text in Transport Settings › Terms and Booking Policies.
"""

import html

import frappe
from frappe import _
from frappe.utils import cint, flt

from ednix_transport.booking import round_trip


def terms_required() -> bool:
	return bool(cint(frappe.get_cached_doc("Transport Settings").get("require_terms_acceptance")))


def _brand_name() -> str:
	from ednix_transport.website.context import get_brand

	return html.unescape(get_brand().name)


def _num(value) -> str:
	value = flt(value)
	return str(int(value)) if value.is_integer() else str(value)


def refund_policy_text() -> str:
	settings = frappe.get_cached_doc("Transport Settings")
	rules = sorted(
		settings.cancellation_policy or [], key=lambda r: flt(r.hours_before_departure), reverse=True
	)
	tiers = [
		_("{0}% if you cancel at least {1} h before departure").format(
			_num(r.refund_percent), _num(r.hours_before_departure)
		)
		for r in rules
		if flt(r.refund_percent) > 0
	]
	if not tiers:
		text = _("Tickets are not refundable.")
	else:
		text = _("The refund depends on how early you cancel: {0}. No refund after that.").format(
			"; ".join(tiers)
		)
	cutoff = flt(settings.cancellation_cutoff_hours)
	if cutoff:
		text += " " + _(
			"You can cancel from My booking up to {0} h before departure, or at any agency."
		).format(_num(cutoff))
	return text


def ticket_validity_text() -> str:
	text = _("A ticket is valid only for the trip, date and seat printed on it.")
	rt = round_trip.get_settings()
	if rt.enabled and rt.allow_open:
		text += " " + _(
			"An open return ticket is valid for {0} days after the outbound departure. Tickets not "
			"used within this period expire automatically and become null and void."
		).format(rt.validity_days)
	return text


def default_policies() -> list[dict]:
	brand = _brand_name()
	return [
		{"title": _("Ticket validity"), "text": ticket_validity_text()},
		{
			"title": _("Mandatory identification"),
			"text": _(
				"Every passenger aged eighteen (18) or over must carry a valid, government-issued "
				"identity document at all times when travelling with {0}. It must match the ID "
				"number given when booking."
			).format(brand),
		},
		{
			"title": _("Mandatory check-in"),
			"text": _(
				"All passengers must be physically present at the {0} departure terminal and "
				"complete check-in at least thirty (30) minutes before the scheduled departure time."
			).format(brand),
		},
		{"title": _("Cancellations and refunds"), "text": refund_policy_text()},
	]


def booking_policies() -> list[dict]:
	"""[{title, text}]: the policies from the settings (one per line, "Title: text"), or the
	built-in ones."""
	custom = (frappe.get_cached_doc("Transport Settings").get("booking_policies") or "").strip()
	if not custom:
		return default_policies()
	policies = []
	for line in custom.splitlines():
		line = line.strip()
		if not line:
			continue
		title, sep, text = line.partition(":")
		if sep and len(title) <= 60:
			policies.append({"title": title.strip(), "text": text.strip()})
		else:
			policies.append({"title": "", "text": line})
	return policies


def default_terms() -> list[dict]:
	"""[{heading, paragraphs}] of the built-in terms and conditions."""
	brand = _brand_name()
	policies = {p["title"]: p["text"] for p in default_policies()}
	return [
		{
			"heading": _("About these terms"),
			"paragraphs": [
				_(
					"These terms apply to every ticket bought from {0}, on this website, by phone or at "
					"an agency. By booking, you accept them for yourself and for every passenger on "
					"your booking."
				).format(brand)
			],
		},
		{
			"heading": _("Booking and payment"),
			"paragraphs": [
				_(
					"A booking is confirmed once it is paid in full. Unpaid bookings are cancelled "
					"automatically when the payment deadline passes, and their seats are released."
				),
				_("The price shown at checkout is the full price of the ticket."),
			],
		},
		{
			"heading": _("Ticket validity"),
			"paragraphs": [
				policies[_("Ticket validity")],
				_(
					"Each ticket is personal and carries a QR code that is checked at boarding. A "
					"ticket can be used only once."
				),
			],
		},
		{"heading": _("Mandatory identification"), "paragraphs": [policies[_("Mandatory identification")]]},
		{"heading": _("Mandatory check-in"), "paragraphs": [policies[_("Mandatory check-in")]]},
		{"heading": _("Cancellations and refunds"), "paragraphs": [policies[_("Cancellations and refunds")]]},
		{
			"heading": _("Personal data"),
			"paragraphs": [
				_(
					"The names, phone numbers and identity document numbers you give are used to issue "
					"the tickets, to check identity at boarding and to draw up the passenger lists "
					"required for road travel. You confirm they are correct."
				)
			],
		},
	]


def terms_html() -> str | None:
	"""The operator's own terms (Text Editor HTML), or None to show the built-in ones."""
	custom = (frappe.get_cached_doc("Transport Settings").get("terms_and_conditions") or "").strip()
	if not custom or not html.unescape(frappe.utils.strip_html(custom)).strip():
		return None
	return frappe.utils.sanitize_html(custom)
