import frappe
from frappe import _
from frappe.utils import add_to_date, flt, get_datetime, now_datetime

from ednix_transport.accounting.payment_entry import create_and_submit_payment_entry
from ednix_transport.accounting.sales_invoice import create_and_submit_booking_invoices
from ednix_transport.booking import round_trip
from ednix_transport.booking.fare_engine import calculate_seat_pricing, get_currency_precision
from ednix_transport.booking.seat_locking import (
	SeatUnavailableError,
	assert_schedule_bookable,
	hash_token,
	lock_inventory_rows,
	lock_schedule,
	normalize_seat_number,
	release_holds_for_booking,
)
from ednix_transport.ticketing.ticket_generator import issue_tickets_for_booking

BOOKING_CHANNELS = ("Website", "Agency", "Walk-in", "Corporate", "API")


def _get_leaf_default(doctype: str, selling_setting: str, preferred: tuple[str, ...]) -> str | None:
	"""ERPNext rejects group nodes on a Customer; Selling Settings often holds the root group."""
	candidates = [frappe.db.get_single_value("Selling Settings", selling_setting), *preferred]
	for name in candidates:
		if name and frappe.db.get_value(doctype, name, "is_group") == 0:
			return name
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="lft asc")


def get_or_create_erpnext_customer(customer_name: str, phone: str, email: str | None = None) -> str:
	"""Finds a Customer by mobile number (exact), otherwise creates an Individual customer.

	Matching by email is deliberately not done: a guest typing someone else's
	email must not be able to attach bookings to that customer.
	"""
	phone = (phone or "").strip()
	if phone:
		existing = frappe.db.get_value("Customer", {"mobile_no": phone, "disabled": 0}, "name")
		if existing:
			return existing

	customer_group = _get_leaf_default("Customer Group", "customer_group", ("Individual",))
	territory = _get_leaf_default("Territory", "territory", ("Cameroon", "Cameroun"))

	cust = frappe.new_doc("Customer")
	cust.customer_name = customer_name.strip()
	cust.customer_type = "Individual"
	cust.customer_group = customer_group
	cust.territory = territory
	if phone:
		cust.mobile_no = phone
	if email:
		cust.email_id = email.strip()
	cust.insert(ignore_permissions=True)
	return cust.name


ID_TYPES = ("National ID (CNI)", "Passport", "Driver License", "Other")


def validate_passenger_id(id_type, id_number, idx, full_name=None) -> tuple[str, str]:
	"""Every traveller must give one identity document: its type and its number."""
	id_type = (id_type or "").strip()
	id_number = (id_number or "").strip()
	who = f"#{idx} ({full_name})" if full_name else f"#{idx}"
	if not id_type or not id_number:
		frappe.throw(
			_("Passenger {0}: an identity document is required (ID type and ID number).").format(who),
			title=_("ID document required"),
		)
	if id_type not in ID_TYPES:
		frappe.throw(_("Passenger {0}: unknown ID type {1}.").format(who, id_type))
	if len(id_number) < 3 or len(id_number) > 60:
		frappe.throw(_("Passenger {0}: enter a valid ID number.").format(who))
	return id_type, id_number


def _clean_passengers(passengers: list[dict], customer_phone: str) -> list[dict]:
	if not passengers or not isinstance(passengers, list):
		frappe.throw(_("At least one passenger is required."))
	cleaned = []
	for idx, pax in enumerate(passengers, start=1):
		if not isinstance(pax, dict):
			frappe.throw(_("Passenger #{0} is malformed.").format(idx))
		full_name = (pax.get("full_name") or "").strip()
		seat_number = normalize_seat_number(pax.get("seat_number"))
		if not full_name:
			frappe.throw(_("Passenger #{0}: Full Name is required.").format(idx))
		if not seat_number:
			frappe.throw(_("Passenger #{0}: Seat Number is required.").format(idx))
		id_type, id_number = validate_passenger_id(
			pax.get("identification_type"), pax.get("identification_number"), idx, full_name
		)
		cleaned.append(
			{
				"full_name": full_name[:140],
				"telephone": (pax.get("telephone") or customer_phone or "").strip(),
				"email": (pax.get("email") or "").strip(),
				"identification_type": id_type,
				"identification_number": id_number,
				"special_assistance": pax.get("special_assistance") or "",
				"seat_number": seat_number,
			}
		)
	return cleaned


def create_booking_from_holds(
	schedule: str,
	hold_token: str,
	passengers: list[dict],
	customer_name: str,
	customer_phone: str,
	customer_email: str | None = None,
	booking_channel: str = "Website",
	branch: str | None = None,
	journey_type: str | None = None,
	return_mode: str | None = None,
	return_schedule: str | None = None,
	return_hold_token: str | None = None,
):
	"""Turns an active hold batch into a Transport Booking in Pending Payment.

	For a round trip, ``return_mode`` is "Dated" (return seats held under ``return_hold_token``
	on ``return_schedule``, one ``return_seat_number`` per passenger) or "Open" (return paid
	now, trip chosen later). See booking.round_trip.

	The holds are locked (FOR UPDATE) so a double-submitted checkout cannot create
	two bookings, and are extended to the booking's payment deadline so the seats
	stay reserved while the customer pays.
	"""
	customer_name = (customer_name or "").strip()
	customer_phone = (customer_phone or "").strip()
	if not customer_name or not customer_phone:
		frappe.throw(_("Customer name and phone are required."))
	if booking_channel not in BOOKING_CHANNELS:
		frappe.throw(_("Invalid booking channel {0}.").format(booking_channel))
	if not hold_token:
		raise SeatUnavailableError(_("Seat reservation hold is invalid or has expired."))

	rt_request = round_trip.parse_request(
		journey_type, return_mode, return_schedule, return_hold_token, passengers or []
	)
	passengers = _clean_passengers(passengers, customer_phone)

	if rt_request and rt_request["mode"] == "Dated":
		round_trip.lock_schedules([schedule, rt_request["schedule"]])
	else:
		lock_schedule(schedule)
	sched = frappe.get_doc("Transport Schedule", schedule)
	assert_schedule_bookable(sched)
	now = now_datetime()

	active_holds = frappe.db.sql(
		"""
		SELECT name, seat_number, expires_at, booking
		FROM `tabSeat Hold`
		WHERE schedule = %s AND hold_token_hash = %s AND status = 'Active'
		ORDER BY seat_number ASC
		FOR UPDATE
		""",
		(schedule, hash_token(hold_token)),
		as_dict=True,
	)
	if not active_holds:
		raise SeatUnavailableError(_("Seat reservation hold is invalid or has expired."))
	if any(h.booking for h in active_holds):
		frappe.throw(_("This seat hold has already been used for a booking."), SeatUnavailableError)

	hold_by_seat = {}
	for h in active_holds:
		if get_datetime(h.expires_at) <= now:
			raise SeatUnavailableError(_("Seat hold for seat {0} has expired.").format(h.seat_number))
		hold_by_seat[h.seat_number] = h.name

	requested_seats = [p["seat_number"] for p in passengers]
	if sorted(requested_seats) != sorted(hold_by_seat):
		frappe.throw(
			_("Passenger seat assignments must match the held seats ({0}).").format(
				", ".join(sorted(hold_by_seat))
			)
		)

	inventory = {r.seat_number: r for r in lock_inventory_rows(schedule, requested_seats)}
	for seat_num, hold_name in hold_by_seat.items():
		inv = inventory.get(seat_num)
		if not inv or inv.status != "Held" or inv.active_hold != hold_name:
			raise SeatUnavailableError(_("Seat {0} is no longer held for you.").format(seat_num))

	dated = None
	if rt_request and rt_request["mode"] == "Dated":
		dated = round_trip.lock_dated_return(rt_request, sched, now)

	customer = get_or_create_erpnext_customer(customer_name, customer_phone, customer_email)
	expiry_minutes = int(
		frappe.db.get_single_value("Transport Settings", "default_booking_expiry_minutes") or 30
	)
	payment_deadline = add_to_date(now, minutes=expiry_minutes)

	booking = frappe.new_doc("Transport Booking")
	booking.company = sched.company
	booking.transport_company = sched.transport_company
	booking.branch = branch or sched.branch
	booking.customer = customer
	booking.customer_name = customer_name
	booking.customer_phone = customer_phone
	booking.customer_email = (customer_email or "").strip()
	booking.booking_channel = booking_channel
	booking.booking_datetime = now
	booking.schedule = sched.name
	booking.currency = sched.fares[0].currency
	booking.payment_status = "Unpaid"
	booking.booking_status = "Pending Payment"
	booking.payment_deadline = payment_deadline

	tax_templates = set()
	for idx, pax in enumerate(passengers, start=1):
		inv = inventory[pax["seat_number"]]
		pricing = calculate_seat_pricing(sched, inv)
		tax_templates.add(pricing["tax_template"])

		booking.append("passengers", {**pax, "passenger_number": idx, "travel_class": inv.seat_class})
		booking.append(
			"seats",
			{
				"schedule": sched.name,
				"seat_inventory": inv.name,
				"seat_number": pax["seat_number"],
				"passenger_number": idx,
				"fare": pricing["fare"],
				"discount": pricing["discount"],
				"tax_template": pricing["tax_template"],
				"tax_amount": pricing["tax_amount"],
				"total_amount": pricing["total_amount"],
				"hold_reference": hold_by_seat[pax["seat_number"]],
				"status": "Held",
			},
		)

	if rt_request:
		tax_templates |= round_trip.add_return_legs(booking, sched, rt_request, passengers, inventory, dated)

	if len(tax_templates) > 1:
		frappe.throw(
			_("Seats with different tax treatments cannot be combined in one booking. Book them separately.")
		)
	booking.taxes_and_charges = tax_templates.pop()
	booking.insert(ignore_permissions=True)

	hold_expiry = max(payment_deadline, max(get_datetime(h.expires_at) for h in active_holds))
	hold_names = list(hold_by_seat.values())
	if dated:
		hold_expiry = max(hold_expiry, max(get_datetime(e) for e in dated[3]))
		hold_names += list(dated[1].values())
	for hold_name in hold_names:
		frappe.db.set_value(
			"Seat Hold",
			hold_name,
			{"booking": booking.name, "expires_at": hold_expiry},
			update_modified=False,
		)

	frappe.db.commit()
	return booking


def _lock_booking(booking_name: str):
	"""Takes the schedule lock (fresh snapshot, see seat_locking) and then the booking row."""
	schedule = frappe.db.get_value("Transport Booking", booking_name, "schedule")
	if not schedule:
		frappe.throw(_("Booking {0} not found.").format(booking_name), frappe.DoesNotExistError)
	# Round trips also lock their return trips (always in name order, see round_trip.lock_schedules).
	round_trip.lock_schedules(round_trip.booking_schedules(booking_name))
	return frappe.get_doc("Transport Booking", booking_name, for_update=True)


def _validate_payment_transaction(booking, payment_transaction_name: str):
	tx = frappe.db.get_value(
		"Transport Payment Transaction",
		payment_transaction_name,
		["name", "booking", "company", "currency", "amount", "payment_status"],
		as_dict=True,
	)
	if not tx:
		frappe.throw(_("Payment Transaction {0} not found.").format(payment_transaction_name))
	if tx.booking != booking.name:
		frappe.throw(
			_("Payment Transaction {0} does not belong to booking {1}.").format(tx.name, booking.name)
		)
	if tx.company != booking.company or tx.currency != booking.currency:
		frappe.throw(
			_("Payment Transaction {0} company/currency does not match the booking.").format(tx.name)
		)
	if tx.payment_status != "Successful":
		frappe.throw(
			_("Payment Transaction {0} is not verified Successful (status: {1}).").format(
				tx.name, tx.payment_status
			)
		)

	require_full = frappe.db.get_single_value("Transport Settings", "require_payment_before_ticket_issue")
	precision = get_currency_precision(booking.currency)
	already_paid = flt(booking.paid_amount)
	if require_full and booking.booking_status != "Confirmed":
		if flt(already_paid + flt(tx.amount), precision) < flt(booking.grand_total, precision):
			frappe.throw(
				_("Payment of {0} does not cover the booking total of {1}.").format(
					tx.amount, booking.grand_total
				)
			)
	return tx


def confirm_booking_and_post_accounting(
	booking_name: str,
	payment_transaction_name: str | None = None,
	allow_unpaid_credit: bool = False,
) -> dict:
	"""Idempotently confirms a booking and posts it to ERPNext.

	1. Locks the booking, then the seat inventory (FOR UPDATE) and moves Held -> Sold.
	2. Issues one QR-coded Transport Ticket per passenger.
	3. Creates and submits the Sales Invoice(s).
	4. For a verified Payment Transaction, creates and submits the Payment Entry.

	Everything after the initial lock happens in one database transaction: if any
	ERPNext posting fails, the seat sale and tickets are rolled back with it. The
	caller's pending work is committed first (see seat_locking.lock_schedule).
	"""
	booking = _lock_booking(booking_name)
	if booking.booking_status in ("Cancelled", "Expired"):
		frappe.throw(
			_("Cannot confirm {0} booking {1}.").format(booking.booking_status.lower(), booking.name)
		)

	if payment_transaction_name:
		_validate_payment_transaction(booking, payment_transaction_name)
	elif not allow_unpaid_credit and booking.payment_status != "Paid":
		if frappe.db.get_single_value("Transport Settings", "require_payment_before_ticket_issue"):
			frappe.throw(
				_("Verified payment is required before confirming booking {0}.").format(booking.name)
			)

	if booking.booking_status not in ("Confirmed", "Partially Cancelled"):
		_convert_holds_to_sales(booking)
		round_trip.convert_return_holds(booking)

	tickets = issue_tickets_for_booking(booking)
	invoices = create_and_submit_booking_invoices(booking, tickets)

	payment_entry_name = None
	if payment_transaction_name:
		payment_entry_name = create_and_submit_payment_entry(booking, payment_transaction_name, invoices)

	booking.reload()
	frappe.db.commit()

	return {
		"booking": booking.name,
		"booking_status": booking.booking_status,
		"payment_status": booking.payment_status,
		"tickets": [t.name for t in tickets],
		"sales_invoices": invoices,
		"payment_entry": payment_entry_name,
	}


def _convert_holds_to_sales(booking):
	locked_inv = lock_inventory_rows(booking.schedule, [s.seat_number for s in booking.seats])
	inv_map = {r.seat_number: r for r in locked_inv}

	for seat_row in booking.seats:
		inv = inv_map.get(seat_row.seat_number)
		if not inv:
			frappe.throw(_("Inventory record missing for seat {0}.").format(seat_row.seat_number))
		if inv.status == "Sold" and inv.booking != booking.name:
			raise SeatUnavailableError(
				_("Seat {0} was already sold to another booking.").format(seat_row.seat_number)
			)
		if inv.status == "Blocked":
			raise SeatUnavailableError(_("Seat {0} has been blocked.").format(seat_row.seat_number))
		if inv.status == "Held" and inv.active_hold != seat_row.hold_reference:
			# Someone else holds it now (our hold expired and the seat was re-held).
			hold_live = (
				frappe.db.get_value(
					"Seat Hold",
					inv.active_hold,
					["status", "expires_at"],
					as_dict=True,
				)
				if inv.active_hold
				else None
			)
			if (
				hold_live
				and hold_live.status == "Active"
				and get_datetime(hold_live.expires_at) > now_datetime()
			):
				raise SeatUnavailableError(
					_("Seat {0} is held under a different reservation.").format(seat_row.seat_number)
				)

		frappe.db.set_value(
			"Schedule Seat Inventory",
			inv.name,
			{"status": "Sold", "active_hold": None, "booking": booking.name},
			update_modified=False,
		)
		if seat_row.hold_reference:
			frappe.db.set_value(
				"Seat Hold", seat_row.hold_reference, "status", "Converted", update_modified=False
			)
		seat_row.db_set("status", "Confirmed", update_modified=False)

	booking.db_set("booking_status", "Confirmed", update_modified=False)
	frappe.get_doc("Transport Schedule", booking.schedule).sync_available_seats()


def expire_unpaid_bookings() -> int:
	"""Scheduler job: expires unpaid bookings past their deadline and frees their seats."""
	now = now_datetime()
	expired_bookings = frappe.get_all(
		"Transport Booking",
		filters={
			"booking_status": "Pending Payment",
			"payment_status": "Unpaid",
			"payment_deadline": ["<=", now],
		},
		pluck="name",
		limit=200,
	)
	from ednix_transport.payments.gateway import booking_has_open_payment

	for bk_name in expired_bookings:
		booking = _lock_booking(bk_name)
		if booking.booking_status != "Pending Payment" or booking.payment_status != "Unpaid":
			continue
		if booking_has_open_payment(bk_name):
			# A mobile money prompt is still open; the poller will settle it first.
			continue
		release_holds_for_booking(bk_name, "Expired")
		for seat in booking.seats:
			seat.db_set("status", "Cancelled", update_modified=False)
		round_trip.cancel_unsold_legs(booking)
		booking.db_set("booking_status", "Expired")
		frappe.db.commit()
	return len(expired_bookings)
