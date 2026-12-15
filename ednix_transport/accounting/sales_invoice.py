import frappe
from frappe import _
from frappe.utils import flt, nowdate

from ednix_transport.accounting.account_validation import validate_company_accounting_settings
from ednix_transport.accounting.price_list import apply_selling_price_list
from ednix_transport.booking.fare_engine import get_currency_precision


def get_income_account(settings) -> str:
	"""706 Transport Revenue at confirmed sale, or the deferred revenue liability
	(4191/477) when revenue is recognised on trip completion."""
	if settings.revenue_recognition_method == "On Trip Completion":
		return settings.customer_advance_account
	return settings.transport_revenue_account


def get_booking_cost_center(booking_doc, settings) -> str:
	if booking_doc.branch:
		branch_cc = frappe.db.get_value("Transport Branch", booking_doc.branch, "cost_center")
		if branch_cc:
			return branch_cc
	return settings.default_cost_center


def _apply_tax_template(si, tax_template_name: str | None):
	if not tax_template_name:
		si.taxes_and_charges = None
		si.set("taxes", [])
		return
	si.taxes_and_charges = tax_template_name
	tax_doc = frappe.get_cached_doc("Sales Taxes and Charges Template", tax_template_name)
	si.set("taxes", [])
	for tax in tax_doc.taxes:
		si.append(
			"taxes",
			{
				"charge_type": tax.charge_type,
				"account_head": tax.account_head,
				"description": tax.description,
				"rate": tax.rate,
				# Ticket lines always carry the net fare (see fare_engine), so tax is
				# always added on top here, whatever the template says.
				"included_in_print_rate": 0,
				"cost_center": tax.cost_center or si.cost_center,
			},
		)


def _ticket_item_row(settings, sched, tkt, seat_row, income_account, cost_center) -> dict:
	if tkt.get("leg") == "Return":
		trip = tkt.schedule or _("open, valid until {0}").format(tkt.return_valid_until)
		item_name = (
			f"Bus Ticket Return {tkt.return_from_city} - {tkt.return_to_city} ({tkt.seat_number or 'open'})"
		)
		description = f"Return ticket {tkt.name} | Passenger: {tkt.passenger_name} | Seat: {tkt.seat_number or '-'} | Trip: {trip}"
	else:
		item_name = f"Bus Ticket {sched.route} ({tkt.seat_number})"
		description = f"Ticket {tkt.name} | Passenger: {tkt.passenger_name} | Seat: {tkt.seat_number} | Schedule: {sched.name}"
	return {
		"item_code": settings.default_ticket_item,
		"item_name": item_name[:140],
		"description": description,
		"qty": 1,
		"uom": frappe.db.get_value("Item", settings.default_ticket_item, "stock_uom"),
		"rate": flt(seat_row.fare) - flt(seat_row.discount),
		"income_account": income_account,
		"cost_center": cost_center,
		"custom_transport_ticket": tkt.name,
		"custom_seat_number": tkt.seat_number,
	}


def _build_base_sales_invoice(booking_doc, sched, settings, cost_center: str):
	si = frappe.new_doc("Sales Invoice")
	si.company = booking_doc.company
	si.customer = booking_doc.customer
	si.posting_date = nowdate()
	si.set_posting_time = 1
	si.due_date = nowdate()
	si.currency = booking_doc.currency
	si.debit_to = settings.receivable_account
	si.cost_center = cost_center
	si.update_stock = 0
	apply_selling_price_list(si, settings)
	# Keep the invoice total identical to what the customer is charged: no
	# cash rounding on top of the server-side fare calculation.
	si.disable_rounded_total = 1
	# Taxes come only from the booking's template, never from ERPNext defaults.
	si.flags.dont_auto_add_taxes = True
	si.custom_transport_booking = booking_doc.name
	si.custom_transport_schedule = sched.name
	si.custom_transport_route = sched.route
	si.custom_transport_bus = sched.bus
	return si


def _finalise_and_submit(si, tax_template_name, expected_total, currency):
	_apply_tax_template(si, tax_template_name)
	si.set_missing_values()
	# set_missing_values may pull the customer's default taxes; re-apply ours.
	_apply_tax_template(si, tax_template_name)
	si.calculate_taxes_and_totals()

	precision = get_currency_precision(currency)
	tolerance = len(si.items) * (10**-precision)
	if abs(flt(si.grand_total, precision) - flt(expected_total, precision)) > tolerance + 1e-9:
		frappe.throw(
			_(
				"Sales Invoice total {0} does not match the booking amount {1}. Check the tax template configuration."
			).format(si.grand_total, expected_total)
		)

	si.insert(ignore_permissions=True)
	si.submit()
	return si


def _price_rows_by_ticket(booking_doc, tickets) -> dict:
	"""{ticket: the booking row that priced it}: a seat row for outbound tickets, a return leg for
	return tickets. Matched by passenger, since both legs can use the same seat number."""
	seat_by_pax = {s.passenger_number: s for s in booking_doc.seats}
	seat_by_number = {s.seat_number: s for s in booking_doc.seats}
	leg_by_ticket = {leg.ticket: leg for leg in booking_doc.get("return_legs") or [] if leg.ticket}
	rows = {}
	for tkt in tickets:
		if tkt.get("leg") == "Return":
			rows[tkt.name] = leg_by_ticket[tkt.name]
		else:
			rows[tkt.name] = seat_by_pax.get(tkt.get("passenger_number")) or seat_by_number[tkt.seat_number]
	return rows


def create_and_submit_booking_invoices(booking_doc, tickets: list) -> list[str]:
	"""Idempotently creates and submits the Sales Invoice(s) of a confirmed booking.

	'Per Booking' = one invoice with one line per ticket.
	'Per Ticket'  = one invoice per passenger ticket.
	"""
	existing_invoices = frappe.get_all(
		"Sales Invoice",
		filters={"custom_transport_booking": booking_doc.name, "docstatus": 1, "is_return": 0},
		pluck="name",
		order_by="creation asc",
	)
	if existing_invoices:
		if not booking_doc.sales_invoice:
			booking_doc.db_set("sales_invoice", existing_invoices[0], update_modified=False)
		return existing_invoices

	settings = validate_company_accounting_settings(booking_doc.company)
	sched = frappe.get_doc("Transport Schedule", booking_doc.schedule)
	income_account = get_income_account(settings)
	cost_center = get_booking_cost_center(booking_doc, settings)
	tax_template_name = booking_doc.taxes_and_charges
	price_rows = _price_rows_by_ticket(booking_doc, tickets)

	created_invoices = []

	if settings.invoice_mode == "Per Ticket":
		for tkt in tickets:
			seat_row = price_rows[tkt.name]
			si = _build_base_sales_invoice(booking_doc, sched, settings, cost_center)
			si.append("items", _ticket_item_row(settings, sched, tkt, seat_row, income_account, cost_center))
			si = _finalise_and_submit(si, tax_template_name, seat_row.total_amount, booking_doc.currency)

			tkt.db_set(
				{"sales_invoice": si.name, "invoice_item_reference": si.items[0].name}, update_modified=False
			)
			created_invoices.append(si.name)
	else:
		si = _build_base_sales_invoice(booking_doc, sched, settings, cost_center)
		for tkt in tickets:
			si.append(
				"items",
				_ticket_item_row(settings, sched, tkt, price_rows[tkt.name], income_account, cost_center),
			)
		expected = sum(flt(price_rows[t.name].total_amount) for t in tickets)
		si = _finalise_and_submit(si, tax_template_name, expected, booking_doc.currency)

		item_by_ticket = {row.custom_transport_ticket: row.name for row in si.items}
		for tkt in tickets:
			tkt.db_set(
				{"sales_invoice": si.name, "invoice_item_reference": item_by_ticket.get(tkt.name)},
				update_modified=False,
			)
		created_invoices.append(si.name)

	if created_invoices:
		booking_doc.db_set("sales_invoice", created_invoices[0], update_modified=False)

	return created_invoices


def on_sales_invoice_cancel(doc, method=None):
	"""Unlinks a cancelled invoice so the booking can be re-invoiced after correction."""
	booking_name = getattr(doc, "custom_transport_booking", None)
	if not booking_name or not frappe.db.exists("Transport Booking", booking_name):
		return

	if doc.is_return:
		from ednix_transport.accounting.payment_entry import update_booking_payment_status

		frappe.db.sql(
			"UPDATE `tabTransport Ticket` SET credit_note = NULL WHERE credit_note = %s", (doc.name,)
		)
		update_booking_payment_status(booking_name)
		frappe.get_doc("Transport Booking", booking_name).add_comment(
			"Info",
			_(
				"Credit note {0} was cancelled. The tickets stay cancelled; re-issue the credit if needed."
			).format(doc.name),
		)
		return

	frappe.db.sql(
		"""
		UPDATE `tabTransport Ticket`
		SET sales_invoice = NULL, invoice_item_reference = NULL
		WHERE booking = %s AND sales_invoice = %s
		""",
		(booking_name, doc.name),
	)

	remaining = frappe.get_all(
		"Sales Invoice",
		filters={
			"custom_transport_booking": booking_name,
			"docstatus": 1,
			"is_return": 0,
			"name": ["!=", doc.name],
		},
		pluck="name",
		order_by="creation asc",
		limit=1,
	)
	booking = frappe.get_doc("Transport Booking", booking_name)
	booking.db_set("sales_invoice", remaining[0] if remaining else None, update_modified=False)
	booking.add_comment("Info", _("Linked Sales Invoice {0} was cancelled.").format(doc.name))
