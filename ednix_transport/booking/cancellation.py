"""Booking cancellation and refunds.

Cancelling tickets of a confirmed booking:

1. frees their seats (Sold -> Available) under the schedule lock;
2. issues an ERPNext credit note (return Sales Invoice) per original invoice for the
   refunded share of each ticket. The credit note reverses revenue (or deferred revenue)
   and VAT for that share only. The retained share stays invoiced as the cancellation fee;
3. with revenue recognised On Trip Completion, moves the retained share from the deferred
   revenue liability to the revenue account straight away (the trip will never happen for
   that passenger);
4. records a Transport Refund saying how much money is owed back to the customer.

Paying the money back is a separate step (``mark_refund_paid``), done once the payout has
been made by mobile money, cash or bank. It posts a 'Pay' Payment Entry against the credit
notes, so the customer's receivable account ends at zero.

Pending (unpaid) bookings have no accounting yet: cancelling one just releases its seats.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime, nowdate, time_diff_in_hours

from ednix_transport.accounting.account_validation import validate_company_accounting_settings
from ednix_transport.accounting.payment_entry import resolve_receiving_account, update_booking_payment_status
from ednix_transport.booking import round_trip
from ednix_transport.booking.fare_engine import get_currency_precision
from ednix_transport.booking.seat_locking import (
	lock_inventory_rows,
	lock_schedule,
	release_holds_for_booking,
)

CANCELLED_BY = ("Customer", "Agent", "Operator")
CANCELLABLE_BOOKING_STATUSES = ("Pending Payment", "Confirmed", "Partially Cancelled")
DEPARTED_SCHEDULE_STATUSES = ("Boarding", "Departed", "Completed")
PAYOUT_METHODS = ("MTN Mobile Money", "Orange Money", "Agency Cash", "Bank Transfer", "Bank Card")


class CancellationNotAllowed(frappe.ValidationError):
	http_status_code = 409


# --------------------------------------------------------------------------- policy


def get_policy_refund_percent(hours_before_departure: float) -> float:
	"""Refund % of the first policy rule (largest hours first) whose hours are met."""
	settings = frappe.get_cached_doc("Transport Settings")
	rules = sorted(
		settings.cancellation_policy or [], key=lambda r: flt(r.hours_before_departure), reverse=True
	)
	for rule in rules:
		if hours_before_departure >= flt(rule.hours_before_departure):
			return flt(rule.refund_percent)
	return 0.0


def best_policy_refund_percent() -> float:
	"""An open return has no departure yet: it is refunded at the policy's most generous tier."""
	settings = frappe.get_cached_doc("Transport Settings")
	return max([flt(r.refund_percent) for r in settings.cancellation_policy or []], default=0.0)


def _hours_before_departure(sched) -> float:
	return time_diff_in_hours(get_datetime(sched.departure_datetime), now_datetime())


def _check_canceller(cancelled_by: str):
	if cancelled_by not in CANCELLED_BY:
		frappe.throw(_("Invalid value for Cancelled By: {0}").format(cancelled_by))
	if cancelled_by == "Customer" and not cint(
		frappe.get_cached_doc("Transport Settings").allow_customer_cancellation
	):
		raise CancellationNotAllowed(_("Online cancellation is not available. Please contact the agency."))


def _check_trip(sched, cancelled_by: str):
	departed = (
		sched.status in DEPARTED_SCHEDULE_STATUSES or get_datetime(sched.departure_datetime) <= now_datetime()
	)
	if departed:
		raise CancellationNotAllowed(
			_("Trip {0} has already departed and cannot be cancelled.").format(sched.name)
		)
	if cancelled_by == "Customer":
		cutoff = flt(frappe.get_cached_doc("Transport Settings").cancellation_cutoff_hours)
		if _hours_before_departure(sched) < cutoff:
			raise CancellationNotAllowed(
				_("Online cancellation closes {0} hours before departure. Please contact the agency.").format(
					cutoff
				)
			)


def _check_allowed(sched, cancelled_by: str):
	_check_canceller(cancelled_by)
	_check_trip(sched, cancelled_by)


def _ticket_schedule(tkt, scheds: dict):
	if not tkt.schedule:
		return None
	if tkt.schedule not in scheds:
		scheds[tkt.schedule] = frappe.get_doc("Transport Schedule", tkt.schedule)
	return scheds[tkt.schedule]


def _check_ticket(tkt, cancelled_by: str, scheds: dict):
	"""A ticket can be cancelled until its own trip leaves; an open return while it is valid."""
	if tkt.ticket_status not in ("Issued", "Open") or tkt.boarding_status != "Not Boarded":
		raise CancellationNotAllowed(
			_("Ticket {0} has already been used ({1}) and cannot be cancelled.").format(
				tkt.name, tkt.ticket_status
			)
		)
	if tkt.revenue_journal_entry:
		raise CancellationNotAllowed(
			_("Revenue for ticket {0} has already been recognised.").format(tkt.name)
		)
	if tkt.ticket_status == "Open":
		if tkt.return_valid_until and getdate(tkt.return_valid_until) < getdate(nowdate()):
			raise CancellationNotAllowed(
				_("Open return ticket {0} expired on {1}.").format(tkt.name, tkt.return_valid_until)
			)
		return
	_check_trip(_ticket_schedule(tkt, scheds), cancelled_by)


def _ticket_percent(tkt, cancelled_by: str, override: float | None, scheds: dict) -> float:
	if cancelled_by == "Operator":
		return 100.0
	if override is not None and cancelled_by == "Agent":
		percent = flt(override)
	elif tkt.ticket_status == "Open":
		percent = best_policy_refund_percent()
	else:
		percent = get_policy_refund_percent(_hours_before_departure(_ticket_schedule(tkt, scheds)))
	if percent < 0 or percent > 100:
		frappe.throw(_("Refund % must be between 0 and 100."))
	return percent


def _uniform(values):
	values = set(values)
	return values.pop() if len(values) == 1 else None


def _select_tickets(booking, ticket_names, cancelled_by: str, scheds: dict, for_update: bool = False) -> list:
	"""The tickets to cancel. Without a selection: every ticket that can still be cancelled
	(on a round trip whose outbound has left, that is the return)."""
	active = frappe.get_all(
		"Transport Ticket",
		filters={"booking": booking.name, "ticket_status": ["not in", ("Cancelled", "Expired")]},
		pluck="name",
		order_by="name asc",
	)
	if ticket_names:
		ticket_names = list(dict.fromkeys(ticket_names))
		unknown = [t for t in ticket_names if t not in active]
		if unknown:
			raise CancellationNotAllowed(
				_("Tickets {0} are not active tickets of booking {1}.").format(
					", ".join(unknown), booking.name
				)
			)
		tickets = [frappe.get_doc("Transport Ticket", t, for_update=for_update) for t in sorted(ticket_names)]
		for tkt in tickets:
			_check_ticket(tkt, cancelled_by, scheds)
		return tickets

	tickets, first_error = [], None
	for name in active:
		tkt = frappe.get_doc("Transport Ticket", name, for_update=for_update)
		try:
			_check_ticket(tkt, cancelled_by, scheds)
		except CancellationNotAllowed as exc:
			first_error = first_error or exc
			continue
		tickets.append(tkt)
	if not tickets:
		if first_error:
			raise first_error
		raise CancellationNotAllowed(_("Booking {0} has no active tickets to cancel.").format(booking.name))
	return tickets


# --------------------------------------------------------------------------- quote


def get_cancellation_quote(
	booking_name: str,
	ticket_names: list[str] | None = None,
	cancelled_by: str = "Customer",
	refund_percent: float | None = None,
) -> dict:
	"""What cancelling would refund, without changing anything. Raises if not allowed.

	``refund_percent`` in the result is None when the tickets are refunded at different rates
	(e.g. a round trip whose return is further away); each ticket row carries its own.
	"""
	booking = frappe.get_doc("Transport Booking", booking_name)
	if booking.booking_status not in CANCELLABLE_BOOKING_STATUSES:
		raise CancellationNotAllowed(
			_("Booking {0} is {1} and cannot be cancelled.").format(booking.name, booking.booking_status)
		)
	_check_canceller(cancelled_by)
	precision = get_currency_precision(booking.currency)
	outbound = frappe.get_doc("Transport Schedule", booking.schedule)

	if booking.booking_status == "Pending Payment":
		_check_trip(outbound, cancelled_by)
		return {
			"booking": booking.name,
			"booking_status": booking.booking_status,
			"refund_percent": 0,
			"tickets": [],
			"ticket_total": 0,
			"refund_amount": 0,
			"retained_amount": 0,
			"currency": booking.currency,
			"note": _("The booking is not paid yet; cancelling releases the seats."),
		}

	scheds = {}
	tickets = _select_tickets(booking, ticket_names, cancelled_by, scheds)
	rows = []
	for tkt in tickets:
		percent = _ticket_percent(tkt, cancelled_by, refund_percent, scheds)
		sched = _ticket_schedule(tkt, scheds)
		rows.append(
			{
				"ticket": tkt.name,
				"passenger_name": tkt.passenger_name,
				"leg": tkt.leg or "Outbound",
				"ticket_status": tkt.ticket_status,
				"schedule": tkt.schedule,
				"departure": sched.departure_datetime if sched else None,
				"valid_until": tkt.return_valid_until if tkt.ticket_status == "Open" else None,
				"seat_number": tkt.seat_number,
				"ticket_total": flt(tkt.total_amount, precision),
				"refund_percent": percent,
				"refund_amount": flt(flt(tkt.total_amount) * percent / 100, precision),
			}
		)
	total = flt(sum(r["ticket_total"] for r in rows), precision)
	refund_total = flt(sum(r["refund_amount"] for r in rows), precision)
	dated = [s for s in (_ticket_schedule(t, scheds) for t in tickets) if s]
	first = min(dated, key=lambda s: get_datetime(s.departure_datetime)) if dated else None
	return {
		"booking": booking.name,
		"booking_status": booking.booking_status,
		"refund_percent": _uniform(r["refund_percent"] for r in rows),
		"hours_before_departure": flt(_hours_before_departure(first), 2) if first else None,
		"tickets": rows,
		"ticket_total": total,
		"refund_amount": refund_total,
		"retained_amount": flt(total - refund_total, precision),
		"currency": booking.currency,
	}


# --------------------------------------------------------------------------- cancel


def cancel_booking(
	booking_name: str,
	ticket_names: list[str] | None = None,
	reason: str | None = None,
	cancelled_by: str = "Customer",
	refund_percent: float | None = None,
) -> dict:
	"""Cancels a pending booking, or some or all tickets of a confirmed one.

	Runs in one database transaction under the locks of every trip of the booking; on any
	error nothing is changed. Returns a summary including the Transport Refund, if any.
	"""
	from ednix_transport.booking.reservation_engine import _lock_booking

	booking = _lock_booking(booking_name)
	if booking.booking_status not in CANCELLABLE_BOOKING_STATUSES:
		raise CancellationNotAllowed(
			_("Booking {0} is {1} and cannot be cancelled.").format(booking.name, booking.booking_status)
		)
	_check_canceller(cancelled_by)
	reason = (reason or "").strip()[:500] or None
	now = now_datetime()

	if booking.booking_status == "Pending Payment":
		sched = frappe.get_doc("Transport Schedule", booking.schedule)
		_check_trip(sched, cancelled_by)
		result = _cancel_pending(booking, sched, reason, cancelled_by, now)
	else:
		result = _cancel_confirmed(booking, ticket_names, reason, cancelled_by, refund_percent, now)
	frappe.db.commit()
	return result


def _cancel_pending(booking, sched, reason, cancelled_by, now) -> dict:
	from ednix_transport.payments.gateway import booking_has_open_payment

	if cancelled_by != "Operator" and booking_has_open_payment(booking.name):
		raise CancellationNotAllowed(
			_("A mobile money payment for this booking is still in progress. Try again in a few minutes.")
		)
	release_holds_for_booking(booking.name, "Released")
	for seat in booking.seats:
		seat.db_set("status", "Cancelled", update_modified=False)
	round_trip.cancel_unsold_legs(booking)
	booking.db_set(
		{
			"booking_status": "Cancelled",
			"cancelled_at": now,
			"cancelled_by": cancelled_by,
			"cancellation_reason": reason,
		}
	)
	booking.add_comment("Info", _("Booking cancelled by {0}. {1}").format(cancelled_by, reason or ""))
	return {"booking": booking.name, "booking_status": "Cancelled", "refund": None, "refund_amount": 0}


def _cancel_confirmed(booking, ticket_names, reason, cancelled_by, override, now) -> dict:
	scheds = {}
	tickets = _select_tickets(booking, ticket_names, cancelled_by, scheds, for_update=True)
	percent_by_ticket = {t.name: _ticket_percent(t, cancelled_by, override, scheds) for t in tickets}
	precision = get_currency_precision(booking.currency)
	settings = validate_company_accounting_settings(booking.company)

	_free_seats(booking, tickets)

	credit_notes = _issue_credit_notes(booking, tickets, percent_by_ticket, precision)
	credit_by_ticket = {t: cn for cn, ticket_list in credit_notes.items() for t in ticket_list}
	retained_je = _recognise_retained_revenue(booking, tickets, percent_by_ticket, settings)

	credited = flt(
		sum(abs(flt(frappe.db.get_value("Sales Invoice", cn, "grand_total"))) for cn in credit_notes),
		precision,
	)
	refund_due = flt(
		sum(
			-min(0.0, flt(frappe.db.get_value("Sales Invoice", cn, "outstanding_amount")))
			for cn in credit_notes
		),
		precision,
	)
	ticket_total = flt(sum(flt(t.total_amount) for t in tickets), precision)

	original_tx = frappe.db.get_value(
		"Transport Payment Transaction",
		{"booking": booking.name, "payment_status": "Successful"},
		["name", "payment_method", "payer_phone"],
		as_dict=True,
		order_by="creation desc",
	)

	refund = frappe.new_doc("Transport Refund")
	refund.company = booking.company
	refund.booking = booking.name
	refund.schedule = booking.schedule
	refund.customer = booking.customer
	refund.customer_name = booking.customer_name
	refund.customer_phone = booking.customer_phone
	refund.cancelled_by = cancelled_by
	refund.cancelled_at = now
	refund.reason = reason
	refund.currency = booking.currency
	refund.ticket_total = ticket_total
	refund.credited_amount = credited
	refund.retained_amount = flt(ticket_total - credited, precision)
	refund.refund_amount = refund_due
	refund.retained_revenue_entry = retained_je
	refund.status = "Pending" if refund_due > 0 else "Not Required"
	if original_tx:
		refund.original_payment_transaction = original_tx.name
		refund.payout_method = original_tx.payment_method
		refund.payout_phone = original_tx.payer_phone
	for tkt in tickets:
		refund.append(
			"tickets",
			{
				"ticket": tkt.name,
				"passenger_name": tkt.passenger_name,
				"seat_number": tkt.seat_number or _("Open return"),
				"ticket_total": tkt.total_amount,
				"refund_percent": percent_by_ticket[tkt.name],
				"credit_note": credit_by_ticket.get(tkt.name),
			},
		)
	refund.insert(ignore_permissions=True)

	for tkt in tickets:
		percent = percent_by_ticket[tkt.name]
		updates = {
			"ticket_status": "Cancelled",
			"cancelled_at": now,
			"refund": refund.name,
			"refund_percent": percent,
			"credit_note": credit_by_ticket.get(tkt.name),
		}
		if percent > 0:
			updates["payment_status"] = "Refunded"
		if retained_je:
			updates["revenue_journal_entry"] = retained_je
		tkt.db_set(updates, update_modified=False)

	outbound = [t for t in tickets if t.leg != "Return"]
	cancelled_passengers = {cint(t.passenger_number) for t in outbound if t.passenger_number}
	cancelled_seats = {t.seat_number for t in outbound if not t.passenger_number}
	for seat in booking.seats:
		if cint(seat.passenger_number) in cancelled_passengers or seat.seat_number in cancelled_seats:
			seat.db_set("status", "Cancelled", update_modified=False)
	cancelled_returns = {t.name for t in tickets if t.leg == "Return"}
	for leg in booking.get("return_legs") or []:
		if leg.ticket in cancelled_returns:
			leg.db_set("status", "Cancelled", update_modified=False)

	remaining = frappe.db.count(
		"Transport Ticket", {"booking": booking.name, "ticket_status": ["not in", ("Cancelled", "Expired")]}
	)
	booking.db_set(
		{
			"booking_status": "Partially Cancelled" if remaining else "Cancelled",
			"cancelled_at": now,
			"cancelled_by": cancelled_by,
			"cancellation_reason": reason,
		}
	)
	update_booking_payment_status(booking.name)
	uniform = _uniform(percent_by_ticket.values())
	booking.add_comment(
		"Info",
		_("{0} ticket(s) cancelled by {1} with {2} refund ({3}). {4}").format(
			len(tickets),
			cancelled_by,
			f"{uniform:g}%" if uniform is not None else _describe_percents(percent_by_ticket),
			refund.name,
			reason or "",
		),
	)
	return {
		"booking": booking.name,
		"booking_status": "Partially Cancelled" if remaining else "Cancelled",
		"refund": refund.name,
		"refund_status": refund.status,
		"refund_percent": uniform,
		"refund_percent_by_ticket": percent_by_ticket,
		"credited_amount": credited,
		"refund_amount": refund_due,
		"retained_amount": refund.retained_amount,
		"credit_notes": list(credit_notes),
		"cancelled_tickets": [t.name for t in tickets],
	}


def _describe_percents(percent_by_ticket: dict) -> str:
	return ", ".join(f"{t} {p:g}%" for t, p in sorted(percent_by_ticket.items()))


def _free_seats(booking, tickets):
	"""Sold seats of the cancelled tickets go back on sale, trip by trip (in name order, like the
	locks). Open returns hold no seat."""
	by_schedule: dict[str, list[str]] = {}
	for t in tickets:
		if t.schedule and t.seat_number and t.ticket_status != "Open":
			by_schedule.setdefault(t.schedule, []).append(t.seat_number)
	for schedule in sorted(by_schedule):
		for inv in lock_inventory_rows(schedule, by_schedule[schedule]):
			if inv.status == "Sold" and inv.booking == booking.name:
				frappe.db.set_value(
					"Schedule Seat Inventory",
					inv.name,
					{"status": "Available", "booking": None, "active_hold": None},
					update_modified=False,
				)
		frappe.get_doc("Transport Schedule", schedule).sync_available_seats()


def _issue_credit_notes(booking, tickets, percent_by_ticket: dict, precision: int) -> dict[str, list[str]]:
	"""One credit note per original invoice, for the refunded share of each ticket line.

	Returns {credit_note: [tickets]}. Nothing is issued for tickets refunded at 0%.
	"""
	tickets = [t for t in tickets if percent_by_ticket[t.name] > 0]
	if not tickets:
		return {}
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	by_invoice: dict[str, list] = {}
	for tkt in tickets:
		if not tkt.sales_invoice:
			frappe.throw(_("Ticket {0} has no Sales Invoice to credit.").format(tkt.name))
		by_invoice.setdefault(tkt.sales_invoice, []).append(tkt)

	result = {}
	for invoice, inv_tickets in by_invoice.items():
		wanted = {t.name for t in inv_tickets}
		original = frappe.get_doc("Sales Invoice", invoice)
		ticket_by_row = {row.name: row.custom_transport_ticket for row in original.items}
		seat_by_row = {row.name: row.custom_seat_number for row in original.items}
		cn = make_return_doc("Sales Invoice", invoice)
		# The transport custom fields are no_copy, so the return builder drops them:
		# match return lines to the original lines and copy them back.
		cn.items = [row for row in cn.items if ticket_by_row.get(row.sales_invoice_item) in wanted]
		for row in cn.items:
			row.custom_transport_ticket = ticket_by_row[row.sales_invoice_item]
			row.custom_seat_number = seat_by_row[row.sales_invoice_item]
		for field in (
			"custom_transport_booking",
			"custom_transport_schedule",
			"custom_transport_route",
			"custom_transport_bus",
		):
			cn.set(field, original.get(field))
		missing = wanted - {row.custom_transport_ticket for row in cn.items}
		if missing:
			frappe.throw(
				_("Invoice {0} has no line left to credit for tickets {1}.").format(
					invoice, ", ".join(missing)
				)
			)
		for idx, row in enumerate(cn.items, start=1):
			percent = percent_by_ticket[row.custom_transport_ticket]
			row.idx = idx
			row.qty = -1
			row.rate = flt(flt(row.rate) * percent / 100, row.precision("rate"))
			row.price_list_rate = row.rate
			row.discount_percentage = 0
			row.discount_amount = 0
		cn.posting_date = nowdate()
		cn.set_posting_time = 1
		cn.due_date = nowdate()
		cn.disable_rounded_total = 1
		cn.flags.dont_auto_add_taxes = True
		cn.calculate_taxes_and_totals()

		# An unpaid (credit) invoice is reduced directly; a paid one leaves the credit
		# note with its own negative balance, which the refund payment settles.
		original_outstanding = flt(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"))
		cn.update_outstanding_for_self = 0 if original_outstanding >= abs(flt(cn.grand_total)) else 1
		cn.remarks = _("Cancellation of tickets of booking {0}: {1}").format(
			booking.name, _describe_percents({t: percent_by_ticket[t] for t in wanted})
		)
		cn.insert(ignore_permissions=True)
		cn.submit()
		result[cn.name] = sorted(wanted)
	return result


def _recognise_retained_revenue(booking, tickets, percent_by_ticket: dict, settings) -> str | None:
	"""With revenue On Trip Completion, the retained share would otherwise stay in the
	deferred liability forever (cancelled tickets are never recognised)."""
	if settings.revenue_recognition_method != "On Trip Completion":
		return None
	kept = [t for t in tickets if percent_by_ticket[t.name] < 100]
	if not kept:
		return None
	lines = frappe.get_all(
		"Sales Invoice Item",
		filters={
			"custom_transport_ticket": ["in", [t.name for t in kept]],
			"parent": ["in", list({t.sales_invoice for t in kept if t.sales_invoice})],
			"income_account": settings.customer_advance_account,
		},
		fields=["base_net_amount", "cost_center", "custom_transport_ticket"],
	)
	company_precision = get_currency_precision(
		frappe.get_cached_value("Company", booking.company, "default_currency")
	)
	by_cost_center: dict[str, float] = {}
	for line in lines:
		percent = percent_by_ticket[line.custom_transport_ticket]
		retained = flt(flt(line.base_net_amount) * (100 - percent) / 100, company_precision)
		cc = line.cost_center or settings.default_cost_center
		by_cost_center[cc] = flt(by_cost_center.get(cc, 0) + retained, company_precision)

	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = booking.company
	je.posting_date = nowdate()
	je.user_remark = _("Cancellation fee retained on booking {0} (tickets {1})").format(
		booking.name, ", ".join(sorted(t.name for t in kept))
	)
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
	return je.name


# --------------------------------------------------------------------------- trip cancellation


def cancel_schedule(schedule_name: str, reason: str | None = None) -> dict:
	"""Operator cancels a whole trip: closes it, then cancels every booking with a full refund.

	Each booking is cancelled in its own transaction; failures are reported, not fatal,
	and running this again retries them.
	"""
	lock_schedule(schedule_name)
	sched = frappe.get_doc("Transport Schedule", schedule_name)
	if sched.status in DEPARTED_SCHEDULE_STATUSES or get_datetime(sched.departure_datetime) <= now_datetime():
		raise CancellationNotAllowed(_("Trip {0} has already departed.").format(sched.name))
	sched.db_set({"status": "Cancelled", "booking_open": 0})
	sched.add_comment("Info", _("Trip cancelled. {0}").format(reason or ""))
	frappe.db.commit()

	results = {"schedule": sched.name, "cancelled": [], "failed": []}
	bookings = frappe.get_all(
		"Transport Booking",
		filters={"schedule": sched.name, "booking_status": ["in", CANCELLABLE_BOOKING_STATUSES]},
		pluck="name",
		order_by="creation asc",
	)
	# Unpaid round trips whose return seats are held on this trip go too: they cannot be sold now.
	bookings += [
		b
		for b in frappe.get_all(
			"Transport Booking",
			filters={"return_schedule": sched.name, "booking_status": "Pending Payment"},
			pluck="name",
			order_by="creation asc",
		)
		if b not in bookings
	]
	for name in bookings:
		try:
			outcome = _cancel_for_trip(name, reason)
			results["cancelled"].append(outcome)
		except Exception as exc:
			frappe.db.rollback()
			frappe.log_error(title=f"Trip cancellation failed for {name}")
			results["failed"].append({"booking": name, "error": str(exc)})

	# Paid return tickets on this trip are not refunded: they go back to Open so the passenger
	# can pick another trip (or cancel the open ticket for a refund).
	try:
		lock_schedule(sched.name)
		results["reopened_returns"] = round_trip.reopen_return_tickets_for_schedule(sched.name, reason)
		frappe.db.commit()
	except Exception as exc:
		frappe.db.rollback()
		frappe.log_error(title=f"Reopening return tickets failed for {sched.name}")
		results["reopened_returns"] = []
		results["failed"].append({"booking": None, "error": str(exc)})
	return results


def _cancel_for_trip(booking_name, reason):
	return cancel_booking(
		booking_name, reason=reason or _("Trip cancelled by the operator"), cancelled_by="Operator"
	)


# --------------------------------------------------------------------------- payout


def mark_refund_paid(
	refund_name: str,
	payout_method: str | None = None,
	payout_reference: str | None = None,
	posting_date: str | None = None,
	gateway: str | None = None,
) -> str:
	"""Records that the money was paid back: posts a 'Pay' Payment Entry against the credit notes.

	``gateway="SasPay"`` when the payout went through SasPay: the money left the SasPay wallet."""
	refund = frappe.get_doc("Transport Refund", refund_name, for_update=True)
	if refund.status == "Paid" and refund.payment_entry:
		return refund.payment_entry
	if refund.status != "Pending":
		frappe.throw(_("Refund {0} is {1}; nothing to pay.").format(refund.name, refund.status))
	payout_method = payout_method or refund.payout_method
	if payout_method not in PAYOUT_METHODS:
		frappe.throw(_("Choose how the refund was paid out."))
	payout_reference = (payout_reference or "").strip()
	if not payout_reference:
		frappe.throw(_("Enter the payout reference (provider transaction ID, receipt or bank reference)."))

	booking = frappe.get_doc("Transport Booking", refund.booking)
	settings = validate_company_accounting_settings(booking.company)
	precision = get_currency_precision(booking.currency)
	posting_date = getdate(posting_date or nowdate())

	credit_notes = sorted({row.credit_note for row in refund.tickets if row.credit_note})
	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = "Pay"
	pe.company = booking.company
	pe.posting_date = posting_date
	pe.mode_of_payment = payout_method if frappe.db.exists("Mode of Payment", payout_method) else None
	pe.party_type = "Customer"
	pe.party = booking.customer
	pe.paid_from = resolve_receiving_account(payout_method, booking, settings, gateway)
	pe.paid_to = settings.receivable_account
	pe.paid_amount = flt(refund.refund_amount, precision)
	pe.received_amount = flt(refund.refund_amount, precision)
	pe.reference_no = payout_reference
	pe.reference_date = posting_date
	pe.cost_center = (
		frappe.db.get_value("Transport Branch", booking.branch, "cost_center") if booking.branch else None
	) or settings.default_cost_center
	pe.custom_transport_booking = booking.name
	pe.custom_transport_refund = refund.name

	remaining = flt(refund.refund_amount, precision)
	for cn in credit_notes:
		outstanding = flt(frappe.db.get_value("Sales Invoice", cn, "outstanding_amount"), precision)
		if outstanding >= 0 or remaining <= 0:
			continue
		allocated = min(remaining, abs(outstanding))
		pe.append(
			"references",
			{"reference_doctype": "Sales Invoice", "reference_name": cn, "allocated_amount": -allocated},
		)
		remaining = flt(remaining - allocated, precision)
	if remaining > 0:
		frappe.throw(
			_("The credit notes of refund {0} only have {1} left to pay back.").format(
				refund.name, flt(refund.refund_amount - remaining, precision)
			)
		)

	pe.insert(ignore_permissions=True)
	pe.submit()

	refund.db_set(
		{
			"status": "Paid",
			"payment_entry": pe.name,
			"payout_method": payout_method,
			"payout_reference": payout_reference[:140],
			"paid_at": now_datetime(),
		}
	)
	status = update_booking_payment_status(booking.name)
	if status == "Refunded" and refund.original_payment_transaction:
		frappe.db.set_value(
			"Transport Payment Transaction", refund.original_payment_transaction, "payment_status", "Refunded"
		)
	frappe.db.commit()
	return pe.name


def on_refund_payment_cancel(doc):
	"""Called from the Payment Entry on_cancel hook: the refund is owed again."""
	refund_name = doc.get("custom_transport_refund")
	if not refund_name or not frappe.db.exists("Transport Refund", refund_name):
		return
	refund = frappe.get_doc("Transport Refund", refund_name)
	refund.db_set({"status": "Pending", "payment_entry": None, "paid_at": None, "payout_reference": None})
	if (
		refund.original_payment_transaction
		and frappe.db.get_value(
			"Transport Payment Transaction", refund.original_payment_transaction, "payment_status"
		)
		== "Refunded"
	):
		frappe.db.set_value(
			"Transport Payment Transaction",
			refund.original_payment_transaction,
			"payment_status",
			"Successful",
		)
	refund.add_comment("Info", _("Refund Payment Entry {0} was cancelled.").format(doc.name))
