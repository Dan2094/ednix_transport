from unittest.mock import patch

import frappe
from frappe.utils import set_request
from frappe.website.serve import get_response

from ednix_transport.booking.reservation_engine import (
	confirm_booking_and_post_accounting,
	create_booking_from_holds,
)
from ednix_transport.booking.seat_locking import create_seat_holds
from ednix_transport.tests.utils import HOSTESS, TransportTestCase, hostess_id_number
from ednix_transport.ticketing import ticket_generator, verification
from ednix_transport.ticketing.printing import ticket_pass, trip_manifest


class TestTicketFeatures(TransportTestCase):
	"""ID documents, VIP hostess, QR verification page, boarding pass and trip manifest."""

	def setUp(self):
		super().setUp()
		frappe.db.set_single_value("Transport Settings", "website_enabled", 1)
		frappe.local.lang = "en"  # messages are checked in English; other suites switch to French

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None
		super().tearDown()

	def _issued(self, seats=("1A",)):
		"""A paid booking, and {ticket name: raw QR secret} as encoded in each QR code."""
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=seats)
		tx = self._pay(booking)
		with patch.object(
			ticket_generator, "build_qr_payload", wraps=ticket_generator.build_qr_payload
		) as spy:
			confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		secrets = {c.args[0]: c.args[1] for c in spy.call_args_list}
		self.assertEqual(len(secrets), len(seats))
		return sched, booking, secrets

	def _render(self, path, user="Guest", **params):
		frappe.local.request_ip = "127.0.0.1"
		set_request(method="GET", path=path)
		frappe.set_user(user)
		frappe.local.form_dict = frappe._dict(params)  # after set_user, which clears it
		try:
			response = get_response()
			return response.status_code, response.get_data(as_text=True)
		finally:
			frappe.set_user("Administrator")
			frappe.local.request = None

	def _print(self, doctype, name, print_format):
		"""The print format's template rendered for one document (what the print view shows)."""
		from frappe.www.printview import get_print_format

		template = get_print_format(doctype, frappe.get_doc("Print Format", print_format))
		return frappe.render_template(template, {"doc": frappe.get_doc(doctype, name)})

	# ------------------------------------------------------------ ID documents

	def test_every_passenger_needs_an_id_document(self):
		sched = self._create_schedule()
		hold = create_seat_holds(sched.name, ["1C"], session_id="sess-id")
		for missing in ({"identification_type": "Passport"}, {"identification_number": "AA1234567"}, {}):
			with self.assertRaisesRegex(frappe.ValidationError, "identity document is required"):
				create_booking_from_holds(
					schedule=sched.name,
					hold_token=hold["hold_token"],
					passengers=[{"full_name": "No Papers", "seat_number": "1C", **missing}],
					customer_name="No Papers",
					customer_phone="+237690000011",
				)
		booking = create_booking_from_holds(
			schedule=sched.name,
			hold_token=hold["hold_token"],
			passengers=[
				{
					"full_name": "Has Papers",
					"seat_number": "1C",
					"identification_type": "Passport",
					"identification_number": " aa 123-4567 ",
				}
			],
			customer_name="Has Papers",
			customer_phone="+237690000011",
		)
		self.assertEqual(booking.passengers[0].identification_number, "AA1234567")

	def test_id_numbers_must_follow_the_cameroon_formats(self):
		from ednix_transport.booking.id_documents import validate_id_document

		ok = {
			"National ID (CNI)": ["112 233 445", "12345678901234567"],
			"CNI Receipt (Récépissé)": ["CE01/123456"],
			"Passport": ["aa1234567", "01234567"],
			"Residence Permit": ["CS123456"],
			"Driver License": ["CE/123456/18"],
			"Birth Certificate (under 18)": ["123/2015"],
			"Other": ["Carte d'étudiant 42"],
		}
		for id_type, numbers in ok.items():
			for number in numbers:
				validate_id_document(id_type, number, "Test")
		bad = {
			"National ID (CNI)": ["CM1234567", "12345", "1234567890"],
			"Passport": ["P123456", "ABCDEFGHI", "AA12345678"],
			"Driver License": ["ABCDEF"],
			"Other": ["ab"],
		}
		for id_type, numbers in bad.items():
			for number in numbers:
				with self.assertRaisesRegex(frappe.ValidationError, "not a valid"):
					validate_id_document(id_type, number, "Test")

		# A row in Transport Settings replaces the built-in format.
		settings = frappe.get_doc("Transport Settings")
		settings.set(
			"id_number_formats",
			[{"id_type": "National ID (CNI)", "pattern": r"^CM\d{7}$", "hint": "CM + 7 digits"}],
		)
		settings.save(ignore_permissions=True)
		try:
			self.assertEqual(validate_id_document("National ID (CNI)", "cm1234567", "Test")[1], "CM1234567")
			with self.assertRaisesRegex(frappe.ValidationError, "CM \\+ 7 digits"):
				validate_id_document("National ID (CNI)", "112233445", "Test")
			settings.set("id_number_formats", [{"id_type": "Passport", "pattern": "([unclosed"}])
			self.assertRaises(frappe.ValidationError, settings.save)
		finally:
			settings.reload()
			settings.set("id_number_formats", [])
			settings.save(ignore_permissions=True)

	# ------------------------------------------------------------ terms at checkout

	def test_checkout_requires_the_terms_and_shows_the_key_policies(self):
		from ednix_transport.api import public
		from ednix_transport.website import terms

		frappe.db.set_single_value("Transport Settings", "enable_guest_checkout", 1)
		frappe.db.set_single_value("Transport Settings", "require_terms_acceptance", 1)
		sched = self._create_schedule()
		pax = [
			{
				"full_name": "Terms Reader",
				"seat_number": "1D",
				"identification_type": "National ID (CNI)",
				"identification_number": "112233445",
			}
		]
		frappe.set_user("Guest")
		try:
			hold = public.hold_seats(sched.name, ["1D"])["data"]
			with self.assertRaisesRegex(frappe.ValidationError, "terms and conditions"):
				public.create_booking(sched.name, hold["hold_token"], pax, "Terms Reader", "+237690000014")
			res = public.create_booking(
				sched.name, hold["hold_token"], pax, "Terms Reader", "+237690000014", accept_terms=1
			)["data"]
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(
			frappe.db.get_value("Transport Booking", res["booking_reference"], "terms_accepted_at")
		)

		# Built-in policies follow the settings; the operator can write their own.
		titles = [p["title"] for p in terms.booking_policies()]
		self.assertEqual(
			titles,
			[
				"Ticket validity",
				"Mandatory identification",
				"Mandatory check-in",
				"Cancellations and refunds",
			],
		)
		self.assertIn("thirty (30) minutes", terms.booking_policies()[2]["text"])
		self.assertEqual(len({p["text"] for p in terms.booking_policies()}), 4, "no policy is repeated")
		status, html = self._render("travel/book", schedule=sched.name)
		self.assertEqual(status, 200)
		self.assertIn('name="accept_terms"', html)
		self.assertIn('href="/travel/terms"', html)
		self.assertIn("policies-list", html)
		status, html = self._render("travel/terms")
		self.assertEqual(status, 200)
		self.assertIn("policies-list", html)

		frappe.db.set_single_value(
			"Transport Settings", "booking_policies", "Luggage: one bag of 20 kg is included.\nNo pets."
		)
		frappe.clear_document_cache("Transport Settings", "Transport Settings")
		try:
			self.assertEqual(
				terms.booking_policies(),
				[
					{"title": "Luggage", "text": "one bag of 20 kg is included."},
					{"title": "", "text": "No pets."},
				],
			)
		finally:
			frappe.db.set_single_value("Transport Settings", "booking_policies", None)
			frappe.clear_document_cache("Transport Settings", "Transport Settings")

	# ------------------------------------------------------------ VIP hostess

	def test_vip_trips_need_a_hostess_and_other_trips_have_none(self):
		sched = self._create_schedule()
		self.assertEqual(sched.is_vip, 1)
		self.assertEqual(sched.hostess, HOSTESS)

		sched.hostess = None
		with self.assertRaisesRegex(frappe.ValidationError, "Hostess"):
			sched.save(ignore_permissions=True)

		if not frappe.db.exists("Travel Class", "EDX Standard"):
			frappe.get_doc({"doctype": "Travel Class", "class_name": "EDX Standard"}).insert(
				ignore_permissions=True
			)
		sched.reload()
		sched.travel_class = "EDX Standard"
		sched.fares[0].travel_class = "EDX Standard"
		sched.save(ignore_permissions=True)
		self.assertEqual(sched.is_vip, 0)
		self.assertIsNone(sched.hostess)

	# ------------------------------------------------------------ QR verification

	def test_qr_code_opens_the_verification_page(self):
		_sched, booking, secrets = self._issued()
		ticket, secret = next(iter(secrets.items()))
		url = ticket_generator.build_qr_payload(ticket, secret)
		self.assertTrue(url.startswith(frappe.utils.get_url("/travel/verify?t=")))
		self.assertEqual(ticket_generator.parse_qr_payload(url), (ticket, secret))
		self.assertEqual(ticket_generator.verify_ticket_qr(url), ticket)

		status, html = self._render("travel/verify", t=ticket, k=secret)
		self.assertEqual(status, 200)
		self.assertIn('data-verify-state="valid"', html)
		self.assertIn(ticket, html)
		self.assertIn("Passenger 1A", html)
		self.assertIn(booking.name, html)
		self.assertNotIn("112233445", html, "guests only see the masked ID number")
		self.assertIn("3445", html)
		self.assertNotIn("data-board", html, "guests cannot board a passenger")

		status, html = self._render("travel/verify", t=ticket, k="forged")
		self.assertEqual(status, 200)
		self.assertIn('data-verify-state="invalid"', html)
		self.assertNotIn("Passenger 1A", html)

	def test_staff_confirm_boarding_once(self):
		_sched, _booking, secrets = self._issued()
		ticket, secret = next(iter(secrets.items()))

		details = verification.ticket_details(ticket, secret, staff=True)
		self.assertEqual(details["state"], "valid")
		self.assertTrue(details["can_board"])
		self.assertEqual(details["id_number"], "112233445")

		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			verification.board(ticket, secret)
		frappe.set_user("Administrator")

		with self.assertRaises(frappe.ValidationError):
			verification.board(ticket, "forged")

		after = verification.board(ticket, secret)
		self.assertEqual(after["state"], "boarded")
		self.assertEqual(frappe.db.get_value("Transport Ticket", ticket, "boarding_status"), "Boarded")
		# Scanning again shows the ticket as already used, and boarding again changes nothing.
		boarded_at = frappe.db.get_value("Transport Ticket", ticket, "boarded_at")
		self.assertEqual(verification.board(ticket, secret)["state"], "boarded")
		self.assertEqual(frappe.db.get_value("Transport Ticket", ticket, "boarded_at"), boarded_at)

	def test_scanner_page_and_staff_lookup_by_ticket_number(self):
		_sched, _booking, secrets = self._issued()
		ticket, secret = next(iter(secrets.items()))

		# The scanner works for anyone; only staff get the ticket-number lookup and the nav link.
		status, html = self._render("travel/scan")
		self.assertEqual(status, 200)
		self.assertIn("data-scanner", html)
		self.assertIn("/assets/ednix_transport/js/vendor/jsQR.js", html)
		self.assertNotIn("data-scan-lookup", html)
		self.assertNotIn('href="/travel/scan"', html)
		status, html = self._render("travel/scan", user="Administrator")
		self.assertIn("data-scan-lookup", html)
		self.assertIn('href="/travel/scan"', html)

		# A guest cannot look a ticket up without its QR secret.
		status, html = self._render("travel/verify", t=ticket, scan="1")
		self.assertIn('data-verify-state="invalid"', html)
		self.assertNotIn("Passenger 1A", html)
		self.assertIn("/travel/scan", html, "scanned pages offer to scan the next ticket")

		# Staff can, and the page asks them to check the ID document.
		status, html = self._render("travel/verify", user="Administrator", t=ticket.lower(), scan="1")
		self.assertIn('data-verify-state="valid"', html)
		self.assertIn("Passenger 1A", html)
		self.assertIn("verify-by-number", html)
		self.assertIn("data-board", html)
		self.assertEqual(verification.ticket_details("TKT-NOPE", "", staff=True)["state"], "invalid")

		self.assertEqual(verification.board(ticket, "")["state"], "boarded")
		self.assertEqual(verification.ticket_details(ticket, secret, staff=False)["state"], "boarded")

	def test_older_qr_codes_are_still_accepted(self):
		_sched, _booking, secrets = self._issued()
		ticket, secret = next(iter(secrets.items()))
		self.assertEqual(ticket_generator.verify_ticket_qr(f"EDNIX-TKT:{ticket}:{secret}"), ticket)

	# ------------------------------------------------------------ prints

	def test_boarding_pass_and_manifest_prints(self):
		sched, _booking, secrets = self._issued(seats=("1A", "1B"))
		ticket = sorted(secrets)[0]

		bp = ticket_pass(ticket)
		self.assertTrue(bp["qr"].startswith("data:image/png;base64,"))
		self.assertEqual(bp["id_number"], "112233445")
		self.assertRegex(bp["valid"], r"^\d{2}-\d{2}-\d{4}$")
		html = self._print("Transport Ticket", ticket, "Ednix Boarding Pass")
		self.assertIn(ticket, html)
		self.assertIn("data:image/png;base64,", html)

		m = trip_manifest(sched.name)
		self.assertEqual([p["seat"] for p in m["passengers"]], ["1A", "1B"])
		self.assertTrue(all(p["id_number"] == "112233445" for p in m["passengers"]))
		roles = {c["role"]: c for c in m["crew"]}
		self.assertIn("Driver", roles)
		self.assertEqual(roles["Hostess"]["id_number"], hostess_id_number(HOSTESS))
		self.assertRegex(m["departure"], r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}$")
		html = self._print("Transport Schedule", sched.name, "Ednix Trip Manifest")
		self.assertIn("Passenger 1B", html)
		self.assertIn(hostess_id_number(HOSTESS), html)
