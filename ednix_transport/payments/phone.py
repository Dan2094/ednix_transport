"""Cameroon mobile number handling (E.164: +237 followed by 9 digits starting with 6)."""

import re

import frappe
from frappe import _

COUNTRY_CODE = "237"


def normalize_cm_msisdn(phone: str) -> str:
	"""Returns the 12-digit international form, e.g. '237670000000'."""
	digits = re.sub(r"\D", "", phone or "")
	if digits.startswith("00"):
		digits = digits[2:]
	if len(digits) == 9:
		digits = COUNTRY_CODE + digits
	if not re.fullmatch(r"2376\d{8}", digits):
		frappe.throw(_("{0} is not a valid Cameroon mobile number.").format(phone or ""))
	return digits


def local_msisdn(phone: str) -> str:
	"""Returns the 9-digit national form, e.g. '670000000'."""
	return normalize_cm_msisdn(phone)[len(COUNTRY_CODE) :]
