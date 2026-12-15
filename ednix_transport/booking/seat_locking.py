"""Concurrency-safe seat holds.

Locking protocol (used by every operation that changes seat state):

1. ``lock_schedule`` commits the current transaction and then locks the
   ``Transport Schedule`` row as the *first* statement of a new transaction.
   All seat operations of one schedule are therefore serialised, and, because
   InnoDB's REPEATABLE READ snapshot is only taken at the first plain read,
   every read after the lock sees the latest committed data. (Reading anything
   before the lock would freeze an older snapshot, and a competing hold that
   committed meanwhile would be invisible: that bug let several customers hold
   the same seat.)
2. Inventory rows are then locked ``FOR UPDATE`` in seat-number order.
3. Each operation commits immediately, so no lock is held while the customer
   fills in the checkout or approves a Mobile Money prompt.

Because of step 1 these functions commit any pending work of the caller.
"""

import hashlib
import hmac
import secrets

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime


class SeatUnavailableError(frappe.ValidationError):
	http_status_code = 409


class TripUnavailableError(SeatUnavailableError):
	"""The trip itself can no longer be booked: departed, cancelled or closed for booking.
	The website shows its "trip not available" page when it gets this error."""

	http_status_code = 410


def hash_token(raw_token: str) -> str:
	return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_token(raw_token: str, expected_hash: str) -> bool:
	if not raw_token or not expected_hash:
		return False
	return hmac.compare_digest(hash_token(raw_token), expected_hash)


def normalize_seat_number(seat_number) -> str:
	return str(seat_number or "").strip().upper()


def get_hold_duration_minutes() -> int:
	minutes = cint(frappe.db.get_single_value("Transport Settings", "default_seat_hold_minutes"))
	return minutes if minutes > 0 else 10


def get_max_seats_per_booking() -> int:
	limit = cint(frappe.db.get_single_value("Transport Settings", "max_seats_per_booking"))
	return limit if limit > 0 else 10


def lock_schedule(schedule: str):
	"""Commits, then serialises seat operations on ``schedule`` (see module docstring)."""
	frappe.db.commit()
	if not frappe.db.sql("SELECT name FROM `tabTransport Schedule` WHERE name = %s FOR UPDATE", (schedule,)):
		frappe.throw(_("Schedule {0} not found.").format(schedule), frappe.DoesNotExistError)


def lock_inventory_rows(schedule: str, seat_numbers: list[str]) -> list[dict]:
	"""Locks the inventory rows of the given seats (sorted) and returns them."""
	seat_numbers = sorted(set(seat_numbers))
	if not seat_numbers:
		return []
	placeholders = ", ".join(["%s"] * len(seat_numbers))
	return frappe.db.sql(
		f"""
		SELECT name, seat_number, status, active_hold, booking, fare, seat_class
		FROM `tabSchedule Seat Inventory`
		WHERE schedule = %s AND seat_number IN ({placeholders})
		ORDER BY seat_number ASC
		FOR UPDATE
		""",
		[schedule, *seat_numbers],
		as_dict=True,
	)


def assert_schedule_bookable(sched):
	if not sched.booking_open or sched.status not in ("Open for Booking", "Scheduled"):
		frappe.throw(_("Schedule {0} is not open for booking.").format(sched.name), TripUnavailableError)
	now = now_datetime()
	if get_datetime(sched.departure_datetime) <= now:
		frappe.throw(_("Schedule {0} has already departed.").format(sched.name), TripUnavailableError)
	if sched.booking_close_datetime and get_datetime(sched.booking_close_datetime) <= now:
		frappe.throw(_("Booking for schedule {0} is closed.").format(sched.name), TripUnavailableError)


def create_seat_holds(schedule: str, seat_numbers: list[str], session_id: str | None = None) -> dict:
	"""Atomically holds seats and returns a single raw hold_token for the batch.

	Only the SHA-256 hash of the token is stored.
	"""
	if not seat_numbers or not isinstance(seat_numbers, list | tuple):
		frappe.throw(_("At least one seat must be selected."))

	normalized = [normalize_seat_number(s) for s in seat_numbers]
	if any(not s for s in normalized):
		frappe.throw(_("Seat numbers cannot be blank."))
	cleaned_seats = sorted(set(normalized))
	if len(cleaned_seats) != len(normalized):
		frappe.throw(_("Duplicate seat numbers are not allowed in the same request."))
	if len(cleaned_seats) > get_max_seats_per_booking():
		frappe.throw(_("You can hold at most {0} seats at a time.").format(get_max_seats_per_booking()))

	lock_schedule(schedule)
	sched = frappe.get_doc("Transport Schedule", schedule)
	assert_schedule_bookable(sched)

	now = now_datetime()
	expires_at = add_to_date(now, minutes=get_hold_duration_minutes())
	raw_token = secrets.token_urlsafe(32)
	token_hash = hash_token(raw_token)
	session_hash = hash_token(session_id) if session_id else ""

	locked_rows = lock_inventory_rows(schedule, cleaned_seats)
	if len(locked_rows) != len(cleaned_seats):
		found = {r["seat_number"] for r in locked_rows}
		missing = sorted(set(cleaned_seats) - found)
		frappe.throw(_("Invalid seat number(s) for schedule {0}: {1}").format(schedule, ", ".join(missing)))

	for inv in locked_rows:
		if inv["status"] == "Available":
			continue
		if inv["status"] == "Held":
			hold_info = (
				frappe.db.get_value("Seat Hold", inv["active_hold"], ["status", "expires_at"], as_dict=True)
				if inv.get("active_hold")
				else None
			)
			if hold_info and hold_info.status == "Active" and get_datetime(hold_info.expires_at) > now:
				raise SeatUnavailableError(
					_("Seat {0} is temporarily held by another customer.").format(inv["seat_number"])
				)
			# Stale hold (expired, or a Held row without a hold): reclaim it inline.
			if inv.get("active_hold") and hold_info and hold_info.status == "Active":
				frappe.db.set_value(
					"Seat Hold", inv["active_hold"], {"status": "Expired", "released_at": now}
				)
			continue
		raise SeatUnavailableError(
			_("Seat {0} is no longer available (status: {1}).").format(inv["seat_number"], inv["status"])
		)

	hold_records = []
	for inv in locked_rows:
		hold = frappe.new_doc("Seat Hold")
		hold.schedule = schedule
		hold.seat_number = inv["seat_number"]
		hold.hold_token_hash = token_hash
		hold.customer_session_hash = session_hash
		hold.held_at = now
		hold.expires_at = expires_at
		hold.status = "Active"
		hold.insert(ignore_permissions=True)

		frappe.db.set_value(
			"Schedule Seat Inventory",
			inv["name"],
			{"status": "Held", "active_hold": hold.name},
			update_modified=False,
		)
		hold_records.append(
			{
				"hold_id": hold.name,
				"seat_number": inv["seat_number"],
				"seat_class": inv["seat_class"],
				"fare": inv["fare"],
			}
		)

	sched.sync_available_seats()
	frappe.db.commit()

	return {
		"schedule": schedule,
		"hold_token": raw_token,
		"expires_at": str(expires_at),
		"seats": hold_records,
	}


def _release_holds(holds: list[dict], new_status: str, now) -> set:
	"""Marks holds as released/expired and frees inventory rows still pointing at them."""
	affected_schedules = set()
	for h in holds:
		frappe.db.set_value(
			"Seat Hold", h["name"], {"status": new_status, "released_at": now}, update_modified=False
		)
		frappe.db.sql(
			"""
			UPDATE `tabSchedule Seat Inventory`
			SET status = 'Available', active_hold = NULL
			WHERE schedule = %s AND seat_number = %s AND active_hold = %s AND status = 'Held'
			""",
			(h["schedule"], h["seat_number"], h["name"]),
		)
		affected_schedules.add(h["schedule"])
	return affected_schedules


def _sync_schedules(schedule_names):
	for sched_name in schedule_names:
		if frappe.db.exists("Transport Schedule", sched_name):
			frappe.get_doc("Transport Schedule", sched_name).sync_available_seats()


def release_seat_holds_by_token(schedule: str, hold_token: str) -> int:
	"""Customer-initiated release of a hold that has not been turned into a booking."""
	if not hold_token:
		return 0
	lock_schedule(schedule)
	holds = frappe.db.sql(
		"""
		SELECT name, schedule, seat_number, booking
		FROM `tabSeat Hold`
		WHERE schedule = %s AND hold_token_hash = %s AND status = 'Active'
		FOR UPDATE
		""",
		(schedule, hash_token(hold_token)),
		as_dict=True,
	)
	if not holds:
		return 0
	if any(h["booking"] for h in holds):
		frappe.throw(_("These seats belong to a pending booking and cannot be released with the hold token."))

	# Lock inventory in seat order before touching it.
	lock_inventory_rows(schedule, [h["seat_number"] for h in holds])
	_sync_schedules(_release_holds(holds, "Released", now_datetime()))
	frappe.db.commit()
	return len(holds)


def release_holds_for_booking(booking_name: str, new_status: str = "Expired") -> int:
	"""Caller must hold the schedule lock (``lock_schedule``)."""
	holds = frappe.get_all(
		"Seat Hold",
		filters={"booking": booking_name, "status": "Active"},
		fields=["name", "schedule", "seat_number"],
	)
	if not holds:
		return 0
	_sync_schedules(_release_holds(holds, new_status, now_datetime()))
	return len(holds)


def release_expired_holds() -> int:
	"""Scheduler job: releases expired holds and restores their inventory."""
	schedules = frappe.get_all(
		"Seat Hold",
		filters={"status": "Active", "expires_at": ["<=", now_datetime()]},
		pluck="schedule",
		distinct=True,
		limit=200,
	)
	released = 0
	for schedule in schedules:
		if not frappe.db.exists("Transport Schedule", schedule):
			continue
		lock_schedule(schedule)
		now = now_datetime()
		expired = frappe.get_all(
			"Seat Hold",
			filters={"schedule": schedule, "status": "Active", "expires_at": ["<=", now]},
			fields=["name", "schedule", "seat_number"],
		)
		if expired:
			lock_inventory_rows(schedule, [h.seat_number for h in expired])
			_sync_schedules(_release_holds(expired, "Expired", now))
			released += len(expired)
		frappe.db.commit()
	return released
