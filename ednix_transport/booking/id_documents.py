"""Identity documents accepted for travellers, and the number format each must follow.

The formats below are the defaults for documents issued in Cameroon. They can be changed
without a code update in Transport Settings › ID Number Formats: a row there replaces the
default for its document type. Numbers are normalised before they are checked and stored:
upper case, with spaces, dots and dashes removed (``/`` is kept, it is part of some numbers).
"""

import re

import frappe
from frappe import _

CNI = "National ID (CNI)"
CNI_RECEIPT = "CNI Receipt (Récépissé)"
PASSPORT = "Passport"
RESIDENCE_PERMIT = "Residence Permit"
DRIVER_LICENSE = "Driver License"
BIRTH_CERTIFICATE = "Birth Certificate (under 18)"
OTHER = "Other"

ID_TYPES = (CNI, CNI_RECEIPT, PASSPORT, RESIDENCE_PERMIT, DRIVER_LICENSE, BIRTH_CERTIFICATE, OTHER)

# type -> (pattern on the normalised number, what the traveller is told, example)
DEFAULT_FORMATS = {
	CNI: (
		r"^\d{9}$|^\d{17}$",
		"9 digits (card number), or the 17-digit unique identification number, digits only",
		"123456789",
	),
	CNI_RECEIPT: (
		r"^(?=.*\d)[A-Z0-9/]{6,20}$",
		"6 to 20 letters and digits, as printed on the receipt",
		"CE01/123456",
	),
	PASSPORT: (
		r"^(?=.*\d)[A-Z0-9]{8,9}$",
		"8 or 9 letters and digits, as on the passport's data page",
		"AA1234567",
	),
	RESIDENCE_PERMIT: (
		r"^(?=.*\d)[A-Z0-9/]{6,20}$",
		"6 to 20 letters and digits",
		"CS123456",
	),
	DRIVER_LICENSE: (
		r"^(?=.*\d)[A-Z0-9/]{5,20}$",
		"5 to 20 letters and digits",
		"CE/123456/18",
	),
	BIRTH_CERTIFICATE: (
		r"^(?=.*\d)[A-Z0-9/]{3,30}$",
		"the certificate number (3 to 30 letters and digits)",
		"123/2015",
	),
	OTHER: (r"^.{3,60}$", "3 to 60 characters", ""),
}


def normalise(id_type: str, number: str | None) -> str:
	number = (number or "").strip()
	if id_type == OTHER:
		return re.sub(r"\s+", " ", number)
	return re.sub(r"[\s.\-]", "", number).upper()


def get_formats() -> dict:
	"""{type: {"pattern", "hint", "example"}}: the defaults, overridden by the settings rows."""
	formats = {
		id_type: {"pattern": pattern, "hint": hint, "example": example}
		for id_type, (pattern, hint, example) in DEFAULT_FORMATS.items()
	}
	try:
		rows = frappe.get_cached_doc("Transport Settings").get("id_number_formats") or []
	except Exception:
		rows = []
	for row in rows:
		if row.id_type in formats and row.pattern:
			formats[row.id_type] = {
				"pattern": row.pattern,
				"hint": row.hint or formats[row.id_type]["hint"],
				"example": row.example or "",
			}
	return formats


def is_valid(id_type: str, number: str, formats: dict | None = None) -> bool:
	fmt = (formats or get_formats()).get(id_type)
	if not fmt:
		return False
	try:
		return bool(re.fullmatch(fmt["pattern"], number))
	except re.error:
		# A broken pattern in the settings must not block every sale: fall back to the default.
		return bool(re.fullmatch(DEFAULT_FORMATS[id_type][0], number))


def validate_id_document(id_type, id_number, who: str, required: bool = True) -> tuple[str, str]:
	"""Checks and normalises an ID document. ``who`` names the person in error messages."""
	id_type = (id_type or "").strip()
	number = normalise(id_type, id_number)
	if not id_type and not number and not required:
		return "", ""
	if not id_type or not number:
		frappe.throw(
			_("{0}: an identity document is required (ID type and ID number).").format(who),
			title=_("ID document required"),
		)
	if id_type not in ID_TYPES:
		frappe.throw(_("{0}: unknown ID type {1}.").format(who, id_type))
	formats = get_formats()
	if not is_valid(id_type, number, formats):
		fmt = formats[id_type]
		message = _("{0}: {1} is not a valid {2} number. Expected: {3}.").format(
			who, number, _(id_type), _(fmt["hint"])
		)
		if fmt["example"]:
			message += " " + _("Example: {0}.").format(fmt["example"])
		frappe.throw(message, title=_("Invalid ID number"))
	return id_type, number


def validate_id_pattern(pattern: str):
	try:
		re.compile(pattern)
	except re.error as e:
		frappe.throw(_("ID number format {0} is not a valid pattern: {1}").format(pattern, e))
