from frappe import _

from ednix_transport.website import data
from ednix_transport.website.context import build_context


def get_context(context):
	build_context(context, "help", _("Help centre"))
	context.meta_description = _("Answers about booking, payment, tickets, luggage and cancellations.")
	context.faq = data.get_faq(context.lang)
	context.policy = data.get_policy()
	return context
