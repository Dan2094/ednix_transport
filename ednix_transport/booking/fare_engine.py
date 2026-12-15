"""Server-side, authoritative fare and tax calculation.

The numbers produced here are written to the booking and later re-derived by
ERPNext when the Sales Invoice is built. To keep both sides identical:

* the ticket line on the invoice always carries the *net* fare, and the tax rows
  are posted with ``included_in_print_rate = 0`` (see accounting/sales_invoice.py);
* tax templates may only contain "On Net Total" rows, since those are the only
  rows this engine can price per seat;
* amounts are rounded to the currency precision ERPNext uses (0 decimals for XAF
  on most sites), not to a hard-coded 2.
"""

import frappe
from frappe import _
from frappe.utils import flt


def get_currency_precision(currency: str | None = None) -> int:
	from frappe.model.meta import get_field_precision

	df = frappe.get_meta("Sales Invoice").get_field("grand_total")
	return get_field_precision(df, currency=currency)


def get_tax_template_rate(tax_template_name: str | None) -> float:
	"""Returns the combined percentage of an 'On Net Total' only tax template."""
	if not tax_template_name:
		return 0.0
	tax_doc = frappe.get_cached_doc("Sales Taxes and Charges Template", tax_template_name)
	total_rate = 0.0
	for tax in tax_doc.taxes:
		if tax.charge_type != "On Net Total":
			frappe.throw(
				_(
					"Tax template {0} row {1} uses charge type '{2}'. Transport fares support only 'On Net Total' tax rows."
				).format(tax_template_name, tax.idx, tax.charge_type)
			)
		total_rate += flt(tax.rate)
	return total_rate


def ticket_tax_template(fare_row, company: str) -> str | None:
	"""The tax template applied to a ticket, or None when tickets are sold without VAT.

	Tickets are sold tax exclusive by default: no VAT is computed or added, the fare is the
	price. Ticking *Charge VAT on Tickets* in Transport Accounting Settings brings back the
	fare's (or the default) tax template."""
	settings = frappe.db.get_value(
		"Transport Accounting Settings",
		company,
		["charge_vat_on_tickets", "default_tax_template"],
		as_dict=True,
	)
	if not settings or not settings.charge_vat_on_tickets:
		return None
	return fare_row.tax_template or settings.default_tax_template


def get_fare_row(schedule_doc, travel_class: str):
	for row in schedule_doc.fares:
		if row.travel_class == travel_class:
			return row
	for row in schedule_doc.fares:
		if row.travel_class == schedule_doc.travel_class:
			return row
	return schedule_doc.fares[0]


def calculate_seat_pricing(schedule_doc, seat_inventory_doc) -> dict:
	fare_row = get_fare_row(schedule_doc, seat_inventory_doc.seat_class)
	currency = fare_row.currency
	precision = get_currency_precision(currency)

	seat_price = flt(seat_inventory_doc.fare)
	tax_template_name = ticket_tax_template(fare_row, schedule_doc.company)
	price_includes_tax = bool(fare_row.price_includes_tax)
	rate = get_tax_template_rate(tax_template_name)

	if rate and price_includes_tax:
		net_fare = flt(seat_price / (1.0 + rate / 100.0), precision)
	else:
		net_fare = flt(seat_price, precision)

	tax_amount = flt(net_fare * rate / 100.0, precision) if rate else 0.0
	total_amount = flt(net_fare + tax_amount, precision)

	return {
		"fare": net_fare,
		"discount": 0.0,
		"tax_amount": tax_amount,
		"total_amount": total_amount,
		"tax_template": tax_template_name if rate else None,
		"price_includes_tax": price_includes_tax,
		"currency": currency,
	}
