"""What the customer is told when a mobile money payment fails.

Operators and gateways report failures in free text, in French or English
("Solde insuffisant", "LOW_BALANCE_OR_PAYEE_LIMIT_REACHED_OR_NOT_ALLOWED",
"Transaction non confirmée par le client."...). The raw reason stays on the
transaction for staff; the website shows one of these plain messages instead.
The texts can be changed in Mobile Money Settings › Customer Messages.
"""

import re

import frappe
from frappe import _
from frappe.utils import fmt_money

INSUFFICIENT_FUNDS = "insufficient_funds"
NOT_CONFIRMED = "not_confirmed"

_INSUFFICIENT = re.compile(
	r"insuffi|not\s*enough|low[\s_-]*balance|solde|balance|fonds|funds|provision",
	re.IGNORECASE,
)
_NOT_CONFIRMED = re.compile(
	r"confirm|declin|refus|reject|cancel|annul|timeout|time[\s_-]*out|expir|delai|délai|abandon|pin",
	re.IGNORECASE,
)


def failure_kind(reason: str | None) -> str | None:
	"""``insufficient_funds``, ``not_confirmed`` or None (another failure, shown as is)."""
	text = reason or ""
	if _INSUFFICIENT.search(text):
		return INSUFFICIENT_FUNDS
	if _NOT_CONFIRMED.search(text):
		return NOT_CONFIRMED
	return None


def customer_message(tx, settings=None) -> str | None:
	"""The message for a failed or expired payment, or None to keep the provider's text."""
	kind = failure_kind(tx.get("failure_reason") or tx.get("provider_status"))
	if not kind:
		return None
	if settings is None:
		settings = frappe.get_cached_doc("Mobile Money Settings")
	if kind == INSUFFICIENT_FUNDS:
		template = (settings.get("insufficient_balance_message") or "").strip() or _(
			"Your {method} balance is not enough to pay {amount}. Top up your account, keeping a little "
			"extra for the operator fees, then try again or choose another payment method."
		)
	else:
		template = (settings.get("not_confirmed_message") or "").strip() or _(
			"The payment of {amount} was not confirmed. Check that your {method} balance covers the "
			"amount plus the operator fees, then try again and approve the request on your phone."
		)
	values = {
		"amount": fmt_money(tx.get("amount"), currency=tx.get("currency")),
		"method": _(tx.get("payment_method") or "Mobile Money"),
	}
	# Only the two known placeholders are filled: a stray "{...}" in edited text stays as typed.
	return re.sub(r"\{(amount|method)\}", lambda m: str(values[m.group(1)]), template)
