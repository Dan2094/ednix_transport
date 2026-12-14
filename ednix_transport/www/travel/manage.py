import frappe
from frappe import _

from ednix_transport.website import data
from ednix_transport.website.context import build_context, safe_json


def get_context(context):
	build_context(context, "my-booking", _("My booking"))
	context.policy = data.get_policy()
	context.prefill = safe_json(
		{
			"ref": (frappe.form_dict.get("ref") or "").strip()[:40],
			"phone": (frappe.form_dict.get("phone") or "").strip()[:40],
		}
	)
	return context
