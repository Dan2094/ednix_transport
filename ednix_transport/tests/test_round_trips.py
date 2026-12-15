import frappe
from frappe.utils import add_days, add_to_date, flt, getdate, now_datetime, nowdate

from ednix_transport.booking import round_trip
from ednix_transport.booking.cancellation import cancel_booking, cancel_schedule, get_cancellation_quote
from ednix_transport.booking.reservation_engine import (
	confirm_booking_and_post_accounting,
	create_booking_from_holds,
)
from ednix_transport.booking.seat_locking import create_seat_holds
from ednix_transport.tests.utils import (
	BRANCH,
	BUS,
	DRIVER,
	HOSTESS,
	SEAT_CONFIG,
	TransportTestCase,
	make_hostess,
)

RETURN_ROUTE = "EDX-DLA-YDE"
BUS2 = "EDX-TEST-BUS2"
DRIVER2 = "EDX-TEST-DRV2"
HOSTESS2 = "EDX-TEST-HST2"
POLICY = [(48, 90), (24, 75), (2, 50)]


class TestRoundTrips(TransportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Transport Route", RETURN_ROUTE):
			frappe.get_doc(
				{
					"doctype": "Transport Route",
					"route_code": RETURN_ROUTE,
					"route_name": "Douala - Yaounde",
					"company": cls.company,
					"origin_terminal": "EDX-TERM-DLA",
					"destination_terminal": "EDX-TERM-YDE",
					"estimated_duration_minutes": 240,
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Transport Bus", BUS2):
			frappe.get_doc(
				{
					"doctype": "Transport Bus",
					"bus_code": BUS2,
					"registration_number": "LT-200-EDX",
					"company": cls.company,
					"bus_type": "EDX VIP Coach",
					"seat_configuration": SEAT_CONFIG,
				}
			).insert(ignore_permissions=True)
		make_hostess(HOSTESS2, "Awa Njoya")
		if not frappe.db.exists("Transport Driver", DRIVER2):
			frappe.get_doc(
				{
					"doctype": "Transport Driver",
					"driver_code": DRIVER2,
					"full_name": "Marie Fotso",
					"driving_license_number": "CM-D-99882",
					"license_expiry": add_days(nowdate(), 365),
					"telephone": "+237600000003",
				}
			).insert(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.db.sql(
			"UPDATE `tabTransport Schedule` SET status = 'Cancelled' WHERE bus = %s AND status NOT IN ('Cancelled', 'Completed')",
			(BUS2,),
		)
		settings = frappe.get_single("Transport Settings")
		settings.enable_round_trips = 1
		settings.allow_open_returns = 1
		settings.round_trip_discount_percent = 10
		settings.return_booking_cutoff_hours = 12
		settings.open_return_validity_days = 90
		settings.allow_customer_cancellation = 1
		settings.cancellation_cutoff_hours = 2
		settings.set("cancellation_policy", [])
		for hours, percent in POLICY:
			settings.append(
				"cancellation_policy", {"hours_before_departure": hours, "refund_percent": percent}
			)
		settings.save(ignore_permissions=True)
		frappe.db.commit()

	def tearDown(self):
		frappe.db.set_single_value("Transport Settings", "round_trip_discount_percent", 0)
		frappe.db.commit()

	# ------------------------------------------------------------------ helpers

	def _schedule(self, hours, route=None, fare=8000, second_bus=False):
		sched = frappe.new_doc("Transport Schedule")
		sched.company = self.company
		sched.transport_company = self.tc_name
		sched.branch = BRANCH
		sched.route = route or "EDX-YDE-DLA"
		sched.bus = BUS2 if second_bus else BUS
		sched.driver = DRIVER2 if second_bus else DRIVER
		sched.travel_class = "VIP"
		sched.hostess = HOSTESS2 if second_bus else HOSTESS
		sched.departure_datetime = add_to_date(now_datetime(), hours=hours)
		sched.estimated_arrival_datetime = add_to_date(sched.departure_datetime, hours=4)
		sched.append(
			"fares",
			{
				"travel_class": "VIP",
				"fare": fare,
				"currency": self.currency,
				"tax_template": self.tax_template,
			},
		)
		sched.insert(ignore_permissions=True)
		frappe.db.commit()
		return sched

	def _move(self, sched, hours):
		departure = add_to_date(now_datetime(), hours=hours)
		sched.db_set(
			{"departure_datetime": departure, "estimated_arrival_datetime": add_to_date(departure, hours=4)},
			update_modified=False,
		)
		frappe.db.commit()

	def _round_trip(self, outbound, ret=None, seats=("1A", "1B"), return_seats=("1C", "1D")):
		hold = create_seat_holds(outbound.name, list(seats), session_id="rt")
		kwargs = {"journey_type": "Round Trip", "return_mode": "Open"}
		passengers = [
			{
				"identification_type": "National ID (CNI)",
				"identification_number": "112233445",
				"full_name": f"Passenger {s}",
				"telephone": "+237690000002",
				"seat_number": s,
			}
			for s in seats
		]
		if ret:
			rhold = create_seat_holds(ret.name, list(return_seats), session_id="rt")
			kwargs = {
				"journey_type": "Round Trip",
				"return_mode": "Dated",
				"return_schedule": ret.name,
				"return_hold_token": rhold["hold_token"],
			}
			for pax, rs in zip(passengers, return_seats, strict=True):
				pax["return_seat_number"] = rs
		return create_booking_from_holds(
			schedule=outbound.name,
			hold_token=hold["hold_token"],
			passengers=passengers,
			customer_name="Paul Nkeng",
			customer_phone="+237690000002",
			**kwargs,
		)

	def _confirm(self, booking):
		booking.reload()
		tx = self._pay(booking)
		confirm_booking_and_post_accounting(booking.name, payment_transaction_name=tx.name)
		return frappe.get_doc("Transport Booking", booking.name)

	def _tickets(self, booking, leg):
		return frappe.get_all(
			"Transport Ticket",
			filters={"booking": booking.name, "leg": leg},
			fields=["*"],
			order_by="passenger_number asc",
		)

	def _seat(self, sched, seat):
		return frappe.db.get_value(
			"Schedule Seat Inventory", {"schedule": sched.name, "seat_number": seat}, ["status", "booking"]
		)

	# ------------------------------------------------------------------ dated returns

	def test_dated_round_trip_invoices_every_ticket(self):
		outbound = self._schedule(48)
		ret = self._schedule(96, route=RETURN_ROUTE)
		booking = self._round_trip(outbound, ret)

		self.assertEqual(booking.journey_type, "Round Trip")
		self.assertEqual(booking.return_schedule, ret.name)
		self.assertEqual(self._seat(ret, "1C")[0], "Held")
		# Outbound 8000 + 19.25% = 9540; return 8000 - 10% = 7200 + 19.25% = 8586.
		self.assertEqual([flt(leg.total_amount) for leg in booking.return_legs], [8586, 8586])
		self.assertEqual(flt(booking.grand_total), 2 * 9540 + 2 * 8586)

		booking = self._confirm(booking)
		self.assertEqual(booking.booking_status, "Confirmed")
		self.assertEqual(self._seat(ret, "1C"), ("Sold", booking.name))
		returns = self._tickets(booking, "Return")
		self.assertEqual(
			[(t.schedule, t.seat_number, t.ticket_status) for t in returns],
			[
				(ret.name, "1C", "Issued"),
				(ret.name, "1D", "Issued"),
			],
		)
		self.assertEqual(len(self._tickets(booking, "Outbound")), 2)
		self.assertEqual({leg.status for leg in booking.return_legs}, {"Confirmed"})

		invoices = frappe.get_all(
			"Sales Invoice",
			filters={"custom_transport_booking": booking.name, "docstatus": 1},
			fields=["name", "grand_total", "custom_transport_ticket"],
		)
		self.assertEqual(len(invoices), 4)  # 2 outbound + 2 return tickets, one invoice each
		self.assertIn(returns[0].name, [i.custom_transport_ticket for i in invoices])
		self.assertEqual(sum(flt(i.grand_total) for i in invoices), flt(booking.grand_total))
		lines = frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": ["in", [i.name for i in invoices]]},
			fields=["custom_transport_ticket", "net_amount"],
		)
		by_ticket = {line.custom_transport_ticket: flt(line.net_amount) for line in lines}
		self.assertEqual(by_ticket[returns[0].name], 7200)

	def test_return_must_leave_12_hours_ahead_and_after_arrival(self):
		outbound = self._schedule(2)
		too_soon = self._schedule(8, route=RETURN_ROUTE)  # after arrival (6 h) but inside 12 h
		with self.assertRaises(round_trip.ReturnNotAllowed) as ctx:
			self._round_trip(outbound, too_soon, seats=("1A",), return_seats=("1C",))
		self.assertIn("12", str(ctx.exception))

		outbound2 = self._schedule(30)
		before_arrival = self._schedule(32, route=RETURN_ROUTE, second_bus=True)  # outbound arrives at 34 h
		with self.assertRaises(round_trip.ReturnNotAllowed):
			self._round_trip(outbound2, before_arrival, seats=("1A",), return_seats=("1C",))

		wrong_way = self._schedule(60, second_bus=True)
		with self.assertRaises(round_trip.ReturnNotAllowed):
			self._round_trip(outbound2, wrong_way, seats=("1B",), return_seats=("1C",))

	# ------------------------------------------------------------------ open returns

	def test_open_return_is_paid_now_and_booked_later_with_12_hour_rule(self):
		outbound = self._schedule(48)
		booking = self._round_trip(outbound, seats=("1A",))
		self.assertEqual(booking.return_mode, "Open")
		self.assertEqual(flt(booking.grand_total), 9540 + 8586)
		self.assertEqual(
			getdate(booking.return_valid_until), getdate(add_days(outbound.departure_datetime, 90))
		)
		booking = self._confirm(booking)
		[ticket] = self._tickets(booking, "Return")
		self.assertEqual(ticket.ticket_status, "Open")
		self.assertFalse(ticket.schedule)
		self.assertFalse(ticket.seat_number)

		# The passenger travelled out; now chooses a return.
		self._move(outbound, -10)
		soon = self._schedule(6, route=RETURN_ROUTE)
		hold = create_seat_holds(soon.name, ["1B"], session_id="ret")
		with self.assertRaises(round_trip.ReturnNotAllowed):
			round_trip.book_return(booking.name, soon.name, ["1B"], hold_token=hold["hold_token"])

		later = self._schedule(24, route=RETURN_ROUTE)
		options = round_trip.return_options(booking.name, str(getdate(later.departure_datetime)))
		self.assertIn(later.name, [t["name"] for t in options["trips"]])
		self.assertNotIn(soon.name, [t["name"] for t in options["trips"]])

		# The desk "Book Return" dialog lists the allowed trips and their seat map.
		from ednix_transport.api import agency

		desk_trips = agency.return_trips(booking.name, str(getdate(later.departure_datetime)))
		self.assertIn(later.name, [t["name"] for t in desk_trips["trips"]])
		self.assertNotIn(soon.name, [t["name"] for t in desk_trips["trips"]])
		desk_map = agency.return_seat_map(booking.name, later.name)
		seats = {s["seat_number"]: s for s in desk_map["seats"]}
		self.assertEqual(seats["1B"]["status"], "Available")

		hold = create_seat_holds(later.name, ["1B"], session_id="ret")
		round_trip.book_return(booking.name, later.name, ["1B"], hold_token=hold["hold_token"])
		desk_map = agency.return_seat_map(booking.name, later.name)
		self.assertTrue({s["seat_number"]: s for s in desk_map["seats"]}["1B"].get("mine"))
		ticket = frappe.get_doc("Transport Ticket", ticket.name)
		self.assertEqual(
			(ticket.ticket_status, ticket.schedule, ticket.seat_number), ("Issued", later.name, "1B")
		)
		self.assertEqual(self._seat(later, "1B"), ("Sold", booking.name))

		# Moving it to another trip frees the old seat...
		other = self._schedule(50, route=RETURN_ROUTE)
		round_trip.book_return(booking.name, other.name, ["1A"], by="Agent")
		self.assertEqual(self._seat(later, "1B")[0], "Available")
		self.assertEqual(self._seat(other, "1A"), ("Sold", booking.name))

		# ...but not once the return is less than 12 hours away.
		self._move(other, 5)
		late = self._schedule(30, route=RETURN_ROUTE)
		with self.assertRaises(round_trip.ReturnNotAllowed):
			round_trip.book_return(booking.name, late.name, ["1A"], by="Agent")

	def test_expired_open_return_releases_deferred_revenue(self):
		self._set_settings(revenue_recognition_method="On Trip Completion")
		outbound = self._schedule(48)
		booking = self._confirm(self._round_trip(outbound, seats=("1A",)))
		[ticket] = self._tickets(booking, "Return")
		frappe.db.set_value("Transport Ticket", ticket.name, "return_valid_until", add_days(nowdate(), -1))
		frappe.db.commit()

		round_trip.expire_open_returns()
		ticket = frappe.get_doc("Transport Ticket", ticket.name)
		self.assertEqual(ticket.ticket_status, "Expired")
		self.assertTrue(ticket.revenue_journal_entry)
		debit, credit = self._gl_totals(ticket.revenue_journal_entry, self.revenue_account)
		self.assertEqual(credit, 7200)

		# The outbound trip's completion releases only the outbound ticket.
		outbound.reload()
		outbound.status = "Completed"
		outbound.save(ignore_permissions=True)
		je = frappe.db.get_value("Transport Schedule", outbound.name, "revenue_recognition_entry")
		self.assertEqual(self._gl_totals(je, self.revenue_account)[1], 8000)

	# ------------------------------------------------------------------ cancellations

	def test_each_leg_is_refunded_by_its_own_departure(self):
		outbound = self._schedule(30)  # 75% tier
		ret = self._schedule(72, route=RETURN_ROUTE)  # 90% tier
		booking = self._confirm(self._round_trip(outbound, ret, seats=("1A",), return_seats=("1C",)))

		quote = get_cancellation_quote(booking.name)
		self.assertIsNone(quote["refund_percent"])
		self.assertEqual(
			sorted((r["leg"], r["refund_percent"]) for r in quote["tickets"]),
			[("Outbound", 75), ("Return", 90)],
		)
		expected = flt(9540 * 0.75 + 8586 * 0.9, 2)
		self.assertEqual(quote["refund_amount"], expected)

		result = cancel_booking(booking.name, cancelled_by="Customer")
		self.assertEqual(result["booking_status"], "Cancelled")
		self.assertEqual(result["refund_amount"], expected)
		self.assertEqual(self._seat(outbound, "1A")[0], "Available")
		self.assertEqual(self._seat(ret, "1C")[0], "Available")

	def test_return_only_cancellation_after_outbound_departed(self):
		outbound = self._schedule(30)
		booking = self._confirm(self._round_trip(outbound, seats=("1A",)))
		self._move(outbound, -1)

		quote = get_cancellation_quote(booking.name)
		self.assertEqual([(r["leg"], r["refund_percent"]) for r in quote["tickets"]], [("Return", 90)])
		result = cancel_booking(booking.name, cancelled_by="Customer")
		self.assertEqual(result["booking_status"], "Partially Cancelled")
		self.assertEqual(result["refund_amount"], flt(8586 * 0.9, 2))
		[outbound_ticket] = self._tickets(booking, "Outbound")
		self.assertEqual(outbound_ticket.ticket_status, "Issued")

	def test_operator_cancelling_the_return_trip_reopens_the_return(self):
		outbound = self._schedule(30)
		ret = self._schedule(72, route=RETURN_ROUTE)
		booking = self._confirm(self._round_trip(outbound, ret, seats=("1A",), return_seats=("1C",)))

		result = cancel_schedule(ret.name, reason="Bus breakdown")
		[ticket] = self._tickets(booking, "Return")
		self.assertEqual(result["reopened_returns"], [ticket.name])
		self.assertEqual(ticket.ticket_status, "Open")
		self.assertFalse(ticket.schedule)
		self.assertEqual(self._seat(ret, "1C")[0], "Available")
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Confirmed"
		)
		self.assertFalse(frappe.db.exists("Transport Refund", {"booking": booking.name}))

	def test_operator_cancelling_the_outbound_trip_refunds_the_whole_round_trip(self):
		outbound = self._schedule(30)
		ret = self._schedule(72, route=RETURN_ROUTE)
		self._confirm(self._round_trip(outbound, ret, seats=("1A",), return_seats=("1C",)))

		result = cancel_schedule(outbound.name, reason="Road closed")
		self.assertFalse(result["failed"])
		[outcome] = result["cancelled"]
		self.assertEqual(outcome["refund_percent"], 100)
		self.assertEqual(outcome["refund_amount"], 9540 + 8586)
		self.assertEqual(self._seat(ret, "1C")[0], "Available")

	# ------------------------------------------------------------------ website API

	def test_guest_books_an_open_return_online_and_chooses_the_trip_later(self):
		from ednix_transport.api import public, website
		from ednix_transport.website.data import get_booking_details

		frappe.db.set_single_value("Transport Settings", "enable_guest_checkout", 1)
		outbound = self._schedule(48)
		frappe.set_user("Guest")
		try:
			hold = public.hold_seats(outbound.name, ["1A"])["data"]
			res = public.create_booking(
				outbound.name,
				hold["hold_token"],
				[
					{
						"identification_type": "National ID (CNI)",
						"identification_number": "112233445",
						"full_name": "Awa Bello",
						"seat_number": "1A",
					}
				],
				"Awa Bello",
				"+237677001122",
				journey_type="Round Trip",
				return_mode="Open",
				accept_terms=1,
			)["data"]
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(res["journey_type"], "Round Trip")
		self.assertEqual(flt(res["grand_total"]), 9540 + 8586)
		booking = self._confirm(frappe.get_doc("Transport Booking", res["booking_reference"]))

		details = get_booking_details(booking.name)
		self.assertTrue(details["round_trip"]["can_book"])
		[ret] = [t for t in details["tickets"] if t["leg"] == "Return"]
		self.assertEqual((ret["ticket_status"], ret["trip"], ret["qr"]), ("Open", None, None))

		self._move(outbound, -10)
		later = self._schedule(30, route=RETURN_ROUTE)
		day = str(getdate(later.departure_datetime))
		frappe.set_user("Guest")
		try:
			trips = website.my_return_trips(booking.name, "677001122", day)["data"]
			self.assertIn(later.name, [t["name"] for t in trips["trips"]])
			seat_map = website.my_return_seat_map(booking.name, "677001122", later.name)["data"]
			self.assertIn("1C", [s["seat_number"] for s in seat_map["seats"] if s["status"] == "Available"])
			hold = public.hold_seats(later.name, ["1C"])["data"]
			website.book_my_return(booking.name, "677001122", later.name, ["1C"], hold["hold_token"])
			self.assertEqual(frappe.session.user, "Guest")
		finally:
			frappe.set_user("Administrator")
		ticket = frappe.get_doc("Transport Ticket", ret["name"])
		self.assertEqual(
			(ticket.ticket_status, ticket.schedule, ticket.seat_number), ("Issued", later.name, "1C")
		)
		details = get_booking_details(booking.name)
		self.assertTrue(details["round_trip"]["can_change"])

	def test_return_trip_search_applies_discount_and_12_hour_rule(self):
		from ednix_transport.website.data import search_return_trips

		outbound = self._schedule(30)
		ret = self._schedule(48, route=RETURN_ROUTE)
		result = search_return_trips(outbound.name, str(getdate(ret.departure_datetime)))
		[trip] = [t for t in result["trips"] if t["name"] == ret.name]
		self.assertEqual(trip["price_from"], 8586)  # 9540 less 10%
		self.assertEqual(result["from_city"], "Douala")

	def test_round_trip_pages_render(self):
		from urllib.parse import parse_qsl

		from frappe.utils import set_request
		from frappe.website.serve import get_response

		frappe.db.set_single_value("Transport Settings", "website_enabled", 1)
		outbound = self._schedule(48)
		day = str(getdate(outbound.departure_datetime))
		for path, markers in (
			(
				f"travel/search?from=Yaounde&to=Douala&date={day}&trip=round&ret=open",
				[
					'"trip": "round", "ret": "open"',
					'action="/travel/search"',
					'class="search-form compact is-round"',
				],
			),
			(f"travel/book/{outbound.name}?trip=round&ret=open", ['data-panel="return"', '"ret": "open"']),
			(f"travel/book/{outbound.name}?trip=round&ret={day}", [f'"ret": "{day}"', "open_return_prices"]),
			(f"travel/book/{outbound.name}", ['"trip_type": "oneway"']),
		):
			frappe.local.request_ip = "127.0.0.1"
			route, _sep, query = path.partition("?")
			set_request(method="GET", path=route, query_string=query)
			frappe.set_user("Guest")  # resets form_dict, so fill it afterwards
			frappe.local.form_dict = frappe._dict(parse_qsl(query))
			try:
				response = get_response()
			finally:
				frappe.set_user("Administrator")
				frappe.local.request = None
				frappe.local.form_dict = frappe._dict()
			html = response.get_data(as_text=True)
			self.assertEqual(response.status_code, 200, path)
			self.assertNotIn("{{", html, path)
			for marker in markers:
				self.assertIn(marker, html, path)
