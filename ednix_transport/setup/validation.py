import frappe

from ednix_transport.accounting.account_validation import validate_company_accounting_settings
from ednix_transport.setup.install import CUSTOM_FIELDS


@frappe.whitelist()
def run_full_validation(company=None):
	"""Diagnostics: bench --site <site> execute ednix_transport.setup.validation.run_full_validation"""
	frappe.only_for(("System Manager", "Transport Administrator"))
	report = {"status": "PASS", "checks": []}

	def record(name, ok, detail):
		report["checks"].append({"check": name, "passed": bool(ok), "detail": detail})
		if not ok:
			report["status"] = "FAIL"

	installed_apps = frappe.get_installed_apps()
	record("ERPNext Installed", "erpnext" in installed_apps, f"Installed apps: {', '.join(installed_apps)}")

	missing_fields = [
		f"{dt}-{f['fieldname']}"
		for dt, fields in CUSTOM_FIELDS.items()
		for f in fields
		if not frappe.db.exists("Custom Field", f"{dt}-{f['fieldname']}")
	]
	record(
		"Custom Fields",
		not missing_fields,
		"All custom fields present"
		if not missing_fields
		else f"Missing: {', '.join(missing_fields)} (run bench migrate)",
	)

	required_roles = [
		"Transport Administrator",
		"Transport Manager",
		"Booking Agent",
		"Ticketing Officer",
		"Transport Accountant",
	]
	missing_roles = [r for r in required_roles if not frappe.db.exists("Role", r)]
	record(
		"Custom Roles",
		not missing_roles,
		"All roles present" if not missing_roles else f"Missing: {', '.join(missing_roles)}",
	)

	item = frappe.db.get_value("Item", "BUS-TICKET", ["name", "is_stock_item"], as_dict=True)
	record(
		"Default Ticket Item (BUS-TICKET)",
		item and not item.is_stock_item,
		"Exists (non-stock)" if item and not item.is_stock_item else "Missing, or is a stock item",
	)

	companies = [company] if company else frappe.get_all("Transport Accounting Settings", pluck="company")
	if not companies:
		record("Transport Accounting Settings", False, "No Transport Accounting Settings configured yet.")
	for comp in companies:
		try:
			validate_company_accounting_settings(comp)
			record(f"SYSCOHADA Mapping ({comp})", True, "All GL accounts, types and cost centers valid.")
		except Exception as exc:
			frappe.clear_messages()
			record(f"SYSCOHADA Mapping ({comp})", False, str(exc))

	for chk in report["checks"]:
		icon = "[OK]" if chk["passed"] else "[FAIL]"
		print(f"{icon} {chk['check']}: {chk['detail']}")

	return report
