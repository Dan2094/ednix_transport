from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_to_date, getdate, set_request
from frappe.website.serve import get_response

from ednix_transport.api.cancellations import cancel_my_booking
from ednix_transport.api.payments import _get_booking_for_customer, _phone_variants
from ednix_transport.api.public import get_seat_map
from ednix_transport.api.website import booking_details
from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting
from ednix_transport.booking.seat_locking import TripUnavailableError
from ednix_transport.tests.utils import TransportTestCase
from ednix_transport.website import data
from ednix_transport.website.context import build_context, safe_json
from ednix_transport.website.language import set_website_language

PHONE = "+237677554433"


class TestWebsite(TransportTestCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_single_value("Transport Settings", "website_enabled", 1)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None
		super().tearDown()

	# ------------------------------------------------------------ helpers

	def _render(self, path):
		frappe.local.request_ip = "127.0.0.1"
		set_request(method="GET", path=path)
		frappe.set_user("Guest")
		try:
			response = get_response()
			return response.status_code, response.get_data(as_text=True)
		finally:
			frappe.set_user("Administrator")
			frappe.local.request = None

	# ------------------------------------------------------------ tests

	def test_phone_variants_match_local_and_international_formats(self):
		variants = _phone_variants("677 55 44 33")
		for expected in ("677554433", "237677554433", "+237677554433", "+237 677554433"):
			self.assertIn(expected, variants)
		self.assertIn("677554433", _phone_variants("00237 677-55-44-33"))

	def test_customer_lookup_accepts_any_phone_format(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A",), phone=PHONE)
		name = booking.name
		for phone in ("677 55 44 33", "+237677554433", "00237677554433"):
			self.assertEqual(_get_booking_for_customer(name.lower(), phone), name)
		with self.assertRaises(frappe.DoesNotExistError):
			_get_booking_for_customer(name, "699000000")
		with self.assertRaises(frappe.DoesNotExistError):
			_get_booking_for_customer(name, "")

	def test_search_returns_trip_with_gross_price_and_date_strip(self):
		sched = self._create_schedule(fare=8000)
		day = str(getdate(sched.departure_datetime))
		result = data.search_schedules("Yaounde", "Douala", day)
		trip = next((t for t in result["trips"] if t["name"] == sched.name), None)
		self.assertIsNotNone(trip)
		self.assertEqual(trip["price_from"], 8000)
		self.assertEqual(trip["seats_left"], 4)
		strip = {d["date"]: d for d in result["days"]}
		self.assertGreaterEqual(strip[day]["trips"], 1)
		self.assertFalse(data.search_schedules("Douala", "Nowhere", day)["trips"])

	def test_search_includes_tax_when_fare_excludes_it(self):
		sched = self._create_schedule(fare=10000, tax_template=self.tax_template, price_includes_tax=0)
		day = str(getdate(sched.departure_datetime))
		trip = next(
			t for t in data.search_schedules("Yaounde", "Douala", day)["trips"] if t["name"] == sched.name
		)
		self.assertEqual(trip["price_from"], 11925)

	def test_booking_details_follow_the_booking_lifecycle(self):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A", "1B"), phone=PHONE)
		name = booking.name

		frappe.set_user("Guest")
		pending = booking_details(name, "677554433")["data"]
		frappe.set_user("Administrator")
		self.assertTrue(pending["can_pay"])
		self.assertEqual(pending["booking_status"], "Pending Payment")
		self.assertFalse(any(t.get("qr") for t in pending["tickets"]))

		tx = self._pay(booking)
		confirm_booking_and_post_accounting(name, payment_transaction_name=tx.name)

		frappe.set_user("Guest")
		confirmed = booking_details(name, "677554433")["data"]
		frappe.set_user("Administrator")
		self.assertFalse(confirmed["can_pay"])
		self.assertEqual(len(confirmed["tickets"]), 2)
		self.assertEqual(confirmed["booking_status"], "Confirmed")
		self.assertTrue(all(t["qr"].startswith("data:image/") for t in confirmed["tickets"]))
		self.assertIsNotNone(confirmed["cancellation"]["quote"])

	def test_guest_can_cancel_a_paid_booking(self):
		"""Regression: the credit note is built by an ERPNext mapper that checks permissions."""
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A",), phone=PHONE)
		name = booking.name
		tx = self._pay(booking)
		confirm_booking_and_post_accounting(name, payment_transaction_name=tx.name)

		frappe.set_user("Guest")
		result = cancel_my_booking(name, "677554433")
		self.assertEqual(frappe.session.user, "Guest")
		frappe.set_user("Administrator")
		self.assertTrue(result["success"])
		self.assertEqual(frappe.db.get_value("Transport Booking", name, "booking_status"), "Cancelled")
		self.assertTrue(frappe.db.exists("Transport Refund", {"booking": name}))

	def test_pages_render_for_guests(self):
		sched = self._create_schedule()
		day = str(getdate(sched.departure_datetime))
		for path, marker in (
			("travel", 'data-page="home"'),
			(f"travel/search?from=Yaounde&to=Douala&date={day}", 'data-page="search"'),
			(f"travel/book/{sched.name}", sched.name),
			("travel/my-booking", 'data-page="my-booking"'),
			("travel/agencies", 'data-page="agencies"'),
			("travel/help", 'data-page="help"'),
		):
			status, html = self._render(path)
			self.assertEqual(status, 200, path)
			self.assertIn(marker, html, path)

	def test_unknown_trip_shows_no_available_trip_page(self):
		status, html = self._render("travel/book/SCH-DOES-NOT-EXIST")
		self.assertEqual(status, 410)
		self.assertIn("unavailable-card", html)
		self.assertNotIn("Traceback", html)

	def test_trip_no_longer_on_sale_suggests_next_departures(self):
		gone = self._create_schedule()
		later = add_to_date(gone.departure_datetime, days=3)
		frappe.db.set_value(
			"Transport Schedule",
			gone.name,
			{"departure_datetime": later, "estimated_arrival_datetime": add_to_date(later, hours=4)},
		)
		other = self._create_schedule()
		frappe.db.set_value("Transport Schedule", gone.name, "status", "Cancelled")
		status, html = self._render(f"travel/book/{gone.name}")
		self.assertEqual(status, 410)
		self.assertIn("unavailable-card", html)
		self.assertIn('class="alt-trip"', html)
		self.assertNotIn(f"/travel/book/{gone.name}", html)
		alternatives = [t.name for t in data.unavailable_trip(gone.name, limit=500)["alternatives"]]
		self.assertIn(other.name, alternatives)
		self.assertNotIn(gone.name, alternatives)
		# The live views refuse it too, so the booking script can show the same state.
		with self.assertRaises(TripUnavailableError):
			get_seat_map(gone.name)

	def test_unknown_address_shows_the_sites_own_not_found_page(self):
		status, html = self._render("travel/no-such-page")
		self.assertEqual(status, 404)
		self.assertIn('data-page="unavailable"', html)

	def test_page_failure_shows_friendly_error_not_a_traceback(self):
		with patch.object(data, "search_schedules", side_effect=RuntimeError("boom")):
			status, html = self._render("travel/search?from=Yaounde&to=Douala")
		self.assertEqual(status, 500)
		self.assertIn('data-page="unavailable"', html)
		self.assertNotIn("boom", html)
		self.assertNotIn("Traceback", html)

	def test_language_switch_applies_to_signed_in_visitors(self):
		frappe.local.request_ip = "127.0.0.1"
		for lang, text in (("fr", "Réserver"), ("en", "Book a trip")):
			set_request(method="GET", path="travel", headers={"Cookie": f"preferred_language={lang}"})
			frappe.set_user("Administrator")
			frappe.local.lang = "en" if lang == "fr" else "fr"  # the profile's language
			set_website_language()
			try:
				response = get_response()
				html = response.get_data(as_text=True)
			finally:
				frappe.local.request = None
			self.assertIn(f'<html lang="{lang}">', html)
			self.assertIn(text, html)

	def test_disabling_the_website_hides_it(self):
		frappe.db.set_single_value("Transport Settings", "website_enabled", 0)
		frappe.clear_document_cache("Transport Settings", "Transport Settings")
		try:
			with self.assertRaises(frappe.DoesNotExistError):
				build_context(frappe._dict(), "help")
		finally:
			frappe.db.set_single_value("Transport Settings", "website_enabled", 1)
			frappe.clear_document_cache("Transport Settings", "Transport Settings")

	def test_safe_json_cannot_close_the_script_tag(self):
		out = safe_json({"x": "</script><script>alert(1)</script>&"})
		self.assertNotIn("<", out)
		self.assertNotIn(">", out)
		self.assertNotIn("&", out)

	def test_home_page_setting_syncs_website_settings(self):
		settings = frappe.get_single("Transport Settings")
		original = frappe.db.get_single_value("Website Settings", "home_page")
		try:
			settings.use_website_as_home_page = 1
			settings.save(ignore_permissions=True)
			self.assertEqual(frappe.db.get_single_value("Website Settings", "home_page"), "travel")
			settings.use_website_as_home_page = 0
			settings.save(ignore_permissions=True)
			self.assertNotEqual(frappe.db.get_single_value("Website Settings", "home_page"), "travel")
		finally:
			frappe.db.set_single_value("Website Settings", "home_page", original)

	def test_departed_trip_is_not_public(self):
		sched = self._create_schedule()
		self.assertIsNotNone(data.get_public_schedule(sched.name))
		frappe.db.set_value(
			"Transport Schedule", sched.name, "departure_datetime", add_days(sched.departure_datetime, -5)
		)
		self.assertIsNone(data.get_public_schedule(sched.name))

	def test_agency_cash_payment_confirms_an_online_reservation(self):
		from ednix_transport.api.agency import record_agency_payment

		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=("1A", "1B"), phone=PHONE)

		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			record_agency_payment(booking.name)
		frappe.set_user("Administrator")

		res = record_agency_payment(booking.name, "Agency Cash")
		bk = frappe.get_doc("Transport Booking", booking.name)
		self.assertEqual((bk.booking_status, bk.payment_status), ("Confirmed", "Paid"))
		self.assertEqual(res["amount"], bk.grand_total)
		self.assertEqual(frappe.db.count("Transport Ticket", {"booking": bk.name}), 2)
		pe = frappe.db.get_value("Transport Payment Transaction", res["transaction"], "payment_entry")
		self.assertEqual(frappe.db.get_value("Payment Entry", pe, "paid_to"), self.cash_account)

		with self.assertRaises(frappe.ValidationError):
			record_agency_payment(booking.name)
