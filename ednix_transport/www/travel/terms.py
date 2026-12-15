"""Terms and conditions of sale (linked from the checkout's agreement box)."""

from frappe import _

from ednix_transport.website import terms
from ednix_transport.website.context import build_context


def get_context(context):
	build_context(context, "terms", _("Terms and conditions"))
	context.meta_description = _("Terms and conditions of sale and key booking policies.")
	context.custom_terms = terms.terms_html()
	context.sections = terms.default_terms() if not context.custom_terms else []
	context.policies = terms.booking_policies()
	return context
