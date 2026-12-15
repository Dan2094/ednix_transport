"""Selling Price List for ticket invoices.

ERPNext requires a Price List, its currency and an exchange rate on every Sales Invoice.
It normally takes them from the customer, the customer group or Selling Settings; a site
where none of those has one stops with "Value missing for Sales Invoice: Price List".
Ticket invoices therefore take the price list from Transport Accounting Settings.

Fares come from the schedules (see fare_engine), so the price list's item prices are
never used: it must only be a selling price list in the company's currency.
"""

import frappe
from frappe import _

DEFAULT_NAME = "Ednix Transport {currency}"


def _company_currency(company: str) -> str:
	return frappe.get_cached_value("Company", company, "default_currency")


def _usable(name: str | None, currency: str) -> bool:
	return bool(
		name
		and frappe.db.get_value(
			"Price List", {"name": name, "enabled": 1, "selling": 1, "currency": currency}, "name"
		)
	)


def default_selling_price_list(company: str, create: bool = False) -> str | None:
	"""A selling price list in the company's currency: the Selling Settings default, then
	"Standard Selling", then any other one; with ``create``, a new "Ednix Transport <currency>"."""
	currency = _company_currency(company)
	for candidate in (
		frappe.db.get_single_value("Selling Settings", "selling_price_list"),
		"Standard Selling",
	):
		if _usable(candidate, currency):
			return candidate
	found = frappe.db.get_value(
		"Price List", {"enabled": 1, "selling": 1, "currency": currency}, "name", order_by="creation asc"
	)
	if found or not create:
		return found
	price_list = frappe.get_doc(
		{
			"doctype": "Price List",
			"price_list_name": DEFAULT_NAME.format(currency=currency),
			"currency": currency,
			"selling": 1,
			"buying": 0,
			"enabled": 1,
		}
	)
	price_list.insert(ignore_permissions=True)
	return price_list.name


def validate_selling_price_list(name: str | None, company: str):
	if not name:
		frappe.throw(_("Selling Price List is required: ERPNext needs one on every invoice."))
	pl = frappe.db.get_value("Price List", name, ["enabled", "selling", "currency"], as_dict=True)
	if not pl:
		frappe.throw(_("Price List {0} does not exist.").format(name))
	if not pl.enabled:
		frappe.throw(_("Price List {0} is disabled.").format(name))
	if not pl.selling:
		frappe.throw(_("Price List {0} is not a selling price list.").format(name))
	currency = _company_currency(company)
	if pl.currency != currency:
		frappe.throw(
			_("Price List {0} is in {1}; choose one in the company's currency {2}.").format(
				name, pl.currency, currency
			)
		)


def apply_selling_price_list(si, settings):
	"""Puts the Transport Accounting Settings price list on a ticket invoice."""
	name = settings.get("selling_price_list") or default_selling_price_list(settings.company)
	if not name:
		frappe.throw(
			_("Set a Selling Price List in Transport Accounting Settings for company {0}.").format(
				settings.company
			)
		)
	si.selling_price_list = name
	si.price_list_currency = frappe.db.get_value("Price List", name, "currency")
	si.plc_conversion_rate = 1 if si.price_list_currency == _company_currency(settings.company) else None
	# Fares are set by the app: ERPNext pricing rules must not change them.
	si.ignore_pricing_rule = 1


def setup_ticket_price_lists():
	"""On install and migrate: fills the Selling Price List of every company's settings."""
	for row in frappe.get_all(
		"Transport Accounting Settings", filters={"selling_price_list": ["in", ("", None)]}, pluck="name"
	):
		company = frappe.db.get_value("Transport Accounting Settings", row, "company")
		if company and frappe.db.exists("Company", company):
			name = default_selling_price_list(company, create=True)
			frappe.db.set_value("Transport Accounting Settings", row, "selling_price_list", name)
