"""Boarding from the ticket verification page (the link in the ticket's QR code)."""

import frappe

from ednix_transport.ticketing import verification


@frappe.whitelist(methods=["POST"])
def confirm_boarding(ticket: str, key: str) -> dict:
	"""Staff only: marks the scanned ticket as boarded."""
	return verification.board(ticket, key)
