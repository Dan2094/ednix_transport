"""Page renderer for the public website (/travel).

Customers must never see Frappe's "Uncaught Server Exception" screen. Under /travel:

- an unknown address shows the website's own "page not found" page (404);
- a trip that is gone, departed, cancelled or closed shows "no available trip" (410),
  with the next departures on the same route;
- any other failure is logged in Error Log and shows a friendly error page (500).

Redirects, permission errors and a disabled website keep Frappe's usual handling.
"""

import frappe
from frappe.website.page_renderers.template_page import TemplatePage

from ednix_transport.booking.seat_locking import TripUnavailableError

UNAVAILABLE_PAGE = "travel/unavailable"


def is_travel_path(path: str) -> bool:
	path = (path or "").strip("/")
	return path == "travel" or path.startswith("travel/")


class TravelPageRenderer(TemplatePage):
	def can_render(self):
		return is_travel_path(self.path) and self.path.strip("/") != UNAVAILABLE_PAGE

	def render(self):
		if not super().can_render():
			return render_unavailable("page")
		try:
			return super().render()
		except (frappe.Redirect, frappe.PermissionError):
			raise
		except TripUnavailableError:
			return render_unavailable("trip", schedule=frappe.form_dict.get("schedule"))
		except (frappe.DoesNotExistError, frappe.PageDoesNotExistError):
			if not website_enabled():
				raise
			return render_unavailable("page")
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Website page /{self.path.strip('/')} failed")
			return render_unavailable("error")


def website_enabled() -> bool:
	return bool(frappe.db.get_single_value("Transport Settings", "website_enabled"))


def render_unavailable(kind: str, schedule: str | None = None):
	"""Renders the website's "not available" page with the right HTTP status."""
	from ednix_transport.website.data import unavailable_trip

	frappe.local.message_log = []
	info = {}
	if kind == "trip":
		try:
			info = unavailable_trip(schedule)
		except Exception:
			frappe.log_error(title="Website: alternatives for an unavailable trip failed")
	frappe.flags.ednix_unavailable = {"kind": kind, "info": info}
	try:
		return TemplatePage(UNAVAILABLE_PAGE).render()
	finally:
		frappe.flags.ednix_unavailable = None
