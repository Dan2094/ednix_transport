"""Release of deferred transport revenue when a trip is completed.

With revenue recognition 'On Trip Completion', ticket lines on the Sales Invoice
credit the deferred revenue liability (4191/477) instead of 706. When the
schedule is set to Completed, one Journal Entry moves the net ticket revenue of
that schedule from the liability to the 706 revenue account.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from ednix_transport.accounting.account_validation import validate_company_accounting_settings
from ednix_transport.booking.fare_engine import get_currency_precision


def recognize_revenue_for_schedule(schedule_name: str) -> str | None:
	sched = frappe.get_doc("Transport Schedule", schedule_name)
	settings = validate_company_accounting_settings(sched.company)
	if settings.revenue_recognition_method != "On Trip Completion":
		return None

	# Lines of the tickets that travelled on this trip and still sit in the deferred account. Matched
	# on the ticket's own trip: a round trip's return line is on the outbound invoice.
	rows = _deferred_lines(settings, "tt.schedule = %(schedule)s", {"schedule": schedule_name})
	posting_date = getdate(sched.actual_arrival_datetime) if sched.actual_arrival_datetime else nowdate()
	je_name = _post_recognition(
		sched.company,
		settings,
		rows,
		posting_date,
		_("Revenue recognition for completed trip {0}").format(schedule_name),
	)
	if je_name:
		sched.db_set("revenue_recognition_entry", je_name, update_modified=False)
	return je_name


def recognise_ticket_revenue(company: str, ticket_names: list[str], remark: str) -> str | None:
	"""Releases the deferred revenue of specific tickets (e.g. open returns that expired unused)."""
	settings = validate_company_accounting_settings(company)
	if settings.revenue_recognition_method != "On Trip Completion" or not ticket_names:
		return None
	rows = _deferred_lines(settings, "tt.name IN %(tickets)s", {"tickets": tuple(ticket_names)})
	return _post_recognition(company, settings, rows, nowdate(), remark)


def _deferred_lines(settings, condition: str, values: dict) -> list:
	return frappe.db.sql(
		f"""
		SELECT sii.name AS item_row, sii.parent AS sales_invoice, sii.base_net_amount AS amount,
		       sii.cost_center, sii.custom_transport_ticket AS ticket
		FROM `tabSales Invoice Item` sii
		JOIN `tabSales Invoice` si ON si.name = sii.parent
		JOIN `tabTransport Ticket` tt ON tt.name = sii.custom_transport_ticket
		WHERE si.docstatus = 1 AND si.is_return = 0
		  AND {condition}
		  AND sii.income_account = %(deferred)s
		  AND (tt.revenue_journal_entry IS NULL OR tt.revenue_journal_entry = '')
		  AND tt.ticket_status != 'Cancelled'
		""",
		{**values, "deferred": settings.customer_advance_account},
		as_dict=True,
	)


def _post_recognition(company: str, settings, rows: list, posting_date, remark: str) -> str | None:
	if not rows:
		return None
	precision = get_currency_precision(frappe.get_cached_value("Company", company, "default_currency"))
	by_cost_center = {}
	for row in rows:
		cc = row.cost_center or settings.default_cost_center
		by_cost_center[cc] = flt(by_cost_center.get(cc, 0) + flt(row.amount), precision)

	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = company
	je.posting_date = posting_date
	je.user_remark = remark
	for cc, amount in sorted(by_cost_center.items()):
		if amount <= 0:
			continue
		je.append(
			"accounts",
			{
				"account": settings.customer_advance_account,
				"debit_in_account_currency": amount,
				"cost_center": cc,
			},
		)
		je.append(
			"accounts",
			{
				"account": settings.transport_revenue_account,
				"credit_in_account_currency": amount,
				"cost_center": cc,
			},
		)
	if not je.accounts:
		return None
	je.insert(ignore_permissions=True)
	je.submit()

	tickets = [r.ticket for r in rows]
	frappe.db.sql(
		f"""
		UPDATE `tabTransport Ticket` SET revenue_journal_entry = %s
		WHERE name IN ({", ".join(["%s"] * len(tickets))})
		""",
		[je.name, *tickets],
	)
	return je.name


def on_journal_entry_cancel(doc, method=None):
	"""Lets a cancelled recognition entry be re-run by completing the schedule again."""
	frappe.db.sql(
		"UPDATE `tabTransport Ticket` SET revenue_journal_entry = NULL WHERE revenue_journal_entry = %s",
		(doc.name,),
	)
	frappe.db.sql(
		"UPDATE `tabTransport Schedule` SET revenue_recognition_entry = NULL WHERE revenue_recognition_entry = %s",
		(doc.name,),
	)
