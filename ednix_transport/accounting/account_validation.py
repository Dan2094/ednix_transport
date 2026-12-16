import frappe
from frappe import _

TREASURY_ACCOUNT_TYPES = ("Bank", "Cash")


def check_account(
	account_name: str,
	company: str,
	expected_root_type: str | None = None,
	expected_account_type: str | tuple | None = None,
	label: str | None = None,
):
	if not account_name:
		return
	acc = frappe.db.get_value(
		"Account",
		account_name,
		["name", "company", "is_group", "disabled", "root_type", "account_type"],
		as_dict=True,
	)
	prefix = f"{label}: " if label else ""
	if not acc:
		frappe.throw(prefix + _("Account '{0}' does not exist.").format(account_name))
	if acc.company != company:
		frappe.throw(
			prefix
			+ _("Account '{0}' belongs to company '{1}', not '{2}'.").format(
				account_name, acc.company, company
			)
		)
	if acc.is_group:
		frappe.throw(
			prefix
			+ _("Account '{0}' is a Group account. Select a posting ledger account.").format(account_name)
		)
	if acc.disabled:
		frappe.throw(prefix + _("Account '{0}' is disabled.").format(account_name))
	if expected_root_type and acc.root_type != expected_root_type:
		frappe.throw(
			prefix
			+ _("Account '{0}' has root type '{1}', expected '{2}' under the SYSCOHADA mapping.").format(
				account_name, acc.root_type, expected_root_type
			)
		)
	if expected_account_type:
		allowed = (
			(expected_account_type,)
			if isinstance(expected_account_type, str)
			else tuple(expected_account_type)
		)
		if acc.account_type not in allowed:
			frappe.throw(
				prefix
				+ _("Account '{0}' has account type '{1}', expected {2}.").format(
					account_name, acc.account_type or "None", " / ".join(f"'{a}'" for a in allowed)
				)
			)


def validate_accounting_settings_doc(doc):
	company = doc.company
	if not company:
		frappe.throw(_("ERPNext Company is required."))

	# 411 Customer Receivable -> Asset / Receivable
	check_account(doc.receivable_account, company, "Asset", "Receivable", _("Receivable Account"))

	# 4191 / 477 deferred transport revenue -> Liability (never Asset)
	check_account(doc.customer_advance_account, company, "Liability", label=_("Deferred Revenue Account"))
	if doc.customer_advance_account and frappe.db.get_value(
		"Account", doc.customer_advance_account, "account_type"
	) in (
		"Payable",
		"Receivable",
	):
		frappe.throw(_("Deferred Revenue Account must not be a party (Payable/Receivable) account."))

	# 706 Transport Revenue -> Income
	check_account(doc.transport_revenue_account, company, "Income", label=_("Transport Revenue Account"))

	# 443 VAT Collected -> Liability (optional if exempt)
	check_account(doc.vat_account, company, "Liability", label=_("VAT Account"))

	# Mobile money clearing accounts are the 'Paid To' of a Receive Payment Entry;
	# ERPNext's form only offers Bank/Cash ledgers there, and bank reconciliation needs them typed.
	for fieldname, label in (
		("mobile_money_clearing_account", _("Mobile Money Clearing Account")),
		("orange_money_clearing_account", _("Orange Money Clearing Account")),
		("mtn_money_clearing_account", _("MTN Mobile Money Clearing Account")),
		("saspay_clearing_account", _("SasPay Clearing Account")),
	):
		check_account(doc.get(fieldname), company, "Asset", TREASURY_ACCOUNT_TYPES, label)

	check_account(doc.bank_account, company, "Asset", "Bank", _("Bank Account"))
	check_account(doc.cash_account, company, "Asset", "Cash", _("Cash Account"))
	check_account(doc.gateway_fee_account, company, "Expense", label=_("Gateway Fee Account"))

	cc = frappe.db.get_value("Cost Center", doc.default_cost_center, ["company", "is_group"], as_dict=True)
	if not cc or cc.company != company:
		frappe.throw(
			_("Cost Center '{0}' does not belong to company '{1}'.").format(doc.default_cost_center, company)
		)
	if cc.is_group:
		frappe.throw(
			_("Cost Center '{0}' is a group. Select a non-group cost center.").format(doc.default_cost_center)
		)

	from ednix_transport.accounting.price_list import validate_selling_price_list

	validate_selling_price_list(doc.get("selling_price_list"), company)

	if doc.default_ticket_item:
		is_stock = frappe.db.get_value("Item", doc.default_ticket_item, "is_stock_item")
		if is_stock:
			frappe.throw(
				_("Default Ticket Item {0} must be a non-stock service item.").format(doc.default_ticket_item)
			)

	if doc.default_tax_template:
		from ednix_transport.booking.fare_engine import get_tax_template_rate

		tax_company = frappe.db.get_value(
			"Sales Taxes and Charges Template", doc.default_tax_template, "company"
		)
		if tax_company != company:
			frappe.throw(
				_("Tax template {0} belongs to company {1}.").format(doc.default_tax_template, tax_company)
			)
		get_tax_template_rate(doc.default_tax_template)


def validate_company_accounting_settings(company: str):
	if not frappe.db.exists("Transport Accounting Settings", company):
		frappe.throw(_("Transport Accounting Settings not found for company '{0}'.").format(company))
	doc = frappe.get_doc("Transport Accounting Settings", company)
	validate_accounting_settings_doc(doc)
	return doc
