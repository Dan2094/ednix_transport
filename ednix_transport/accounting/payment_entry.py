import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from ednix_transport.accounting.account_validation import validate_company_accounting_settings
from ednix_transport.booking.fare_engine import get_currency_precision


def resolve_receiving_account(payment_method: str, booking_doc, settings, gateway: str | None = None) -> str:
	if gateway == "SasPay":
		# The money sits in the SasPay wallet, not in the operator's merchant account.
		return settings.get("saspay_clearing_account") or settings.mobile_money_clearing_account
	if payment_method == "Orange Money":
		return settings.orange_money_clearing_account or settings.mobile_money_clearing_account
	if payment_method == "MTN Mobile Money":
		return settings.mtn_money_clearing_account or settings.mobile_money_clearing_account
	if payment_method in ("Bank Transfer", "Bank Card"):
		return settings.bank_account
	if payment_method == "Agency Cash":
		if booking_doc.branch:
			branch_cash = frappe.db.get_value("Transport Branch", booking_doc.branch, "cash_account")
			if branch_cash:
				return branch_cash
		return settings.cash_account
	return settings.mobile_money_clearing_account


def _lock_transaction(name: str):
	return frappe.get_doc("Transport Payment Transaction", name, for_update=True)


def create_and_submit_payment_entry(
	booking_doc, payment_transaction_name: str, invoice_names: list[str]
) -> str:
	"""Idempotently creates and submits the Payment Entry for a verified transaction,
	allocated across the booking's Sales Invoices."""
	tx = _lock_transaction(payment_transaction_name)
	if tx.booking != booking_doc.name:
		frappe.throw(
			_("Payment Transaction {0} does not belong to booking {1}.").format(tx.name, booking_doc.name)
		)
	if tx.payment_status != "Successful":
		frappe.throw(
			_("Payment Transaction {0} is not verified Successful (status: {1}).").format(
				tx.name, tx.payment_status
			)
		)

	# Idempotency: one Payment Entry per provider transaction, ever.
	if tx.payment_entry and frappe.db.get_value("Payment Entry", tx.payment_entry, "docstatus") == 1:
		return tx.payment_entry
	existing_pe = frappe.db.get_value(
		"Payment Entry", {"custom_payment_transaction": tx.name, "docstatus": 1}, "name"
	)
	if existing_pe:
		tx.db_set("payment_entry", existing_pe, update_modified=False)
		return existing_pe

	settings = validate_company_accounting_settings(booking_doc.company)
	paid_to_account = resolve_receiving_account(tx.payment_method, booking_doc, settings, tx.get("gateway"))
	cost_center = (
		frappe.db.get_value("Transport Branch", booking_doc.branch, "cost_center")
		if booking_doc.branch
		else None
	) or settings.default_cost_center
	posting_date = getdate(tx.verified_at) if tx.verified_at else getdate(nowdate())
	precision = get_currency_precision(booking_doc.currency)

	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = "Receive"
	pe.company = booking_doc.company
	pe.posting_date = posting_date
	pe.mode_of_payment = tx.payment_method if frappe.db.exists("Mode of Payment", tx.payment_method) else None
	pe.party_type = "Customer"
	pe.party = booking_doc.customer
	pe.paid_from = settings.receivable_account
	pe.paid_to = paid_to_account
	pe.paid_amount = flt(tx.amount, precision)
	pe.received_amount = flt(tx.amount, precision)
	pe.reference_no = tx.provider_transaction_id or tx.transaction_reference
	pe.reference_date = posting_date
	pe.cost_center = cost_center
	pe.custom_transport_booking = booking_doc.name
	pe.custom_payment_transaction = tx.name

	remaining = flt(tx.amount, precision)
	for inv_name in invoice_names:
		if remaining <= 0:
			break
		outstanding = flt(frappe.db.get_value("Sales Invoice", inv_name, "outstanding_amount"), precision)
		if outstanding <= 0:
			continue
		allocated = min(remaining, outstanding)
		pe.append(
			"references",
			{"reference_doctype": "Sales Invoice", "reference_name": inv_name, "allocated_amount": allocated},
		)
		remaining = flt(remaining - allocated, precision)

	pe.insert(ignore_permissions=True)
	pe.submit()

	tx.db_set(
		{"payment_entry": pe.name, "sales_invoice": invoice_names[0] if invoice_names else None},
		update_modified=False,
	)
	_post_gateway_fee(tx, booking_doc, settings, paid_to_account, cost_center, posting_date, precision)
	update_booking_payment_status(booking_doc.name)
	return pe.name


def _post_gateway_fee(tx, booking_doc, settings, clearing_account, cost_center, posting_date, precision):
	"""When the gateway keeps its fee from the money received (SasPay 'Company Pays Fees'),
	the clearing account holds less than the ticket price: move the fee to expense."""
	fee = flt(tx.get("gateway_fee"), precision)
	if fee <= 0 or tx.get("fee_journal_entry"):
		return
	if not settings.gateway_fee_account:
		frappe.get_doc("Transport Booking", booking_doc.name).add_comment(
			"Comment",
			_(
				"The gateway kept a fee of {0} on {1}, but no Gateway Fee Account is set: post it by hand."
			).format(fee, tx.name),
		)
		return
	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = booking_doc.company
	je.posting_date = posting_date
	je.cheque_no = tx.provider_transaction_id or tx.transaction_reference
	je.cheque_date = posting_date
	je.user_remark = _("Gateway fee on payment {0} (booking {1})").format(tx.name, booking_doc.name)
	je.append(
		"accounts",
		{
			"account": settings.gateway_fee_account,
			"debit_in_account_currency": fee,
			"cost_center": cost_center,
		},
	)
	je.append(
		"accounts",
		{"account": clearing_account, "credit_in_account_currency": fee, "cost_center": cost_center},
	)
	je.insert(ignore_permissions=True)
	je.submit()
	tx.db_set("fee_journal_entry", je.name, update_modified=False)


def update_booking_payment_status(booking_name: str):
	"""Recomputes paid/outstanding from submitted Payment Entries (source of truth)."""
	booking = frappe.get_doc("Transport Booking", booking_name)
	precision = get_currency_precision(booking.currency)
	received, refunded = (
		flt(v, precision)
		for v in frappe.db.sql(
			"""
			SELECT COALESCE(SUM(CASE WHEN payment_type = 'Receive' THEN paid_amount ELSE 0 END), 0),
			       COALESCE(SUM(CASE WHEN payment_type = 'Pay' THEN paid_amount ELSE 0 END), 0)
			FROM `tabPayment Entry`
			WHERE custom_transport_booking = %s AND docstatus = 1
			""",
			(booking_name,),
		)[0]
	)
	credited = flt(
		-frappe.db.sql(
			"""
			SELECT COALESCE(SUM(grand_total), 0) FROM `tabSales Invoice`
			WHERE custom_transport_booking = %s AND docstatus = 1 AND is_return = 1
			""",
			(booking_name,),
		)[0][0],
		precision,
	)
	net_paid = flt(received - refunded, precision)
	amount_due = flt(flt(booking.grand_total) - credited, precision)
	outstanding = max(0.0, flt(amount_due - net_paid, precision))
	if refunded > 0:
		pay_status = "Refunded" if net_paid <= 0 else "Partially Refunded"
	elif net_paid <= 0:
		pay_status = "Unpaid"
	elif outstanding <= 0:
		pay_status = "Paid"
	else:
		pay_status = "Partially Paid"

	booking.db_set(
		{
			"paid_amount": net_paid,
			"refunded_amount": refunded,
			"cancelled_amount": credited,
			"outstanding_amount": outstanding,
			"payment_status": pay_status,
		},
		update_modified=False,
	)
	ticket_status = "Paid" if pay_status in ("Refunded", "Partially Refunded") else pay_status
	frappe.db.sql(
		"""
		UPDATE `tabTransport Ticket` SET payment_status = %s
		WHERE booking = %s AND ticket_status != 'Cancelled' AND payment_status != 'Refunded'
		""",
		(ticket_status, booking_name),
	)
	return pay_status


def on_payment_entry_cancel(doc, method=None):
	if doc.get("custom_transport_refund"):
		from ednix_transport.booking.cancellation import on_refund_payment_cancel

		on_refund_payment_cancel(doc)
	tx_name = getattr(doc, "custom_payment_transaction", None)
	if tx_name and frappe.db.exists("Transport Payment Transaction", tx_name):
		frappe.db.set_value(
			"Transport Payment Transaction",
			tx_name,
			{"payment_status": "Reversed", "payment_entry": None},
		)
	booking_name = getattr(doc, "custom_transport_booking", None)
	if booking_name and frappe.db.exists("Transport Booking", booking_name):
		update_booking_payment_status(booking_name)
