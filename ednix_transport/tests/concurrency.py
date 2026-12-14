"""Real multi-connection race check for seat holds.

Usable from the test suite or by hand:
    bench --site <site> execute ednix_transport.tests.concurrency.run_hold_race --kwargs "{'schedule': 'SCH-...'}"
"""

import threading

import frappe


def _worker(site, sites_path, schedule, seats, results, barrier):
	frappe.init(site=site, sites_path=sites_path)
	frappe.connect()
	frappe.set_user("Administrator")
	try:
		from ednix_transport.booking.seat_locking import SeatUnavailableError, create_seat_holds

		barrier.wait()
		try:
			create_seat_holds(schedule, list(seats))
			results.append("won")
		except SeatUnavailableError:
			frappe.db.rollback()
			results.append("lost")
		except Exception as exc:
			frappe.db.rollback()
			results.append(f"error: {exc!r}")
	finally:
		frappe.destroy()


def run_hold_race(schedule: str, seats=("1A", "1B"), workers: int = 8) -> dict:
	"""Starts ``workers`` threads, each with its own DB connection, holding the same seats at once."""
	frappe.db.commit()
	site, sites_path = frappe.local.site, frappe.local.sites_path
	results, barrier = [], threading.Barrier(workers)
	threads = [
		threading.Thread(target=_worker, args=(site, sites_path, schedule, seats, results, barrier))
		for _ in range(workers)
	]
	for t in threads:
		t.start()
	for t in threads:
		t.join(timeout=120)

	active_holds = frappe.db.sql(
		"""
		SELECT seat_number, COUNT(*) FROM `tabSeat Hold`
		WHERE schedule = %s AND status = 'Active' GROUP BY seat_number
		""",
		(schedule,),
	)
	summary = {
		"won": results.count("won"),
		"lost": results.count("lost"),
		"errors": [r for r in results if r.startswith("error")],
		"active_holds_per_seat": {seat: cnt for seat, cnt in active_holds},
	}
	print(summary)
	return summary


def _confirm_worker(site, sites_path, booking, tx, results, barrier):
	frappe.init(site=site, sites_path=sites_path)
	frappe.connect()
	frappe.set_user("Administrator")
	try:
		from ednix_transport.booking.reservation_engine import confirm_booking_and_post_accounting

		barrier.wait()
		try:
			res = confirm_booking_and_post_accounting(booking, payment_transaction_name=tx)
			results.append(("ok", res["payment_entry"], tuple(res["sales_invoices"])))
		except Exception as exc:
			frappe.db.rollback()
			results.append(("error", repr(exc), ()))
	finally:
		frappe.destroy()


def run_confirm_race(booking: str, payment_transaction: str, workers: int = 4) -> dict:
	"""Simulates a payment provider delivering the same callback several times at once."""
	frappe.db.commit()
	site, sites_path = frappe.local.site, frappe.local.sites_path
	results, barrier = [], threading.Barrier(workers)
	threads = [
		threading.Thread(
			target=_confirm_worker, args=(site, sites_path, booking, payment_transaction, results, barrier)
		)
		for _ in range(workers)
	]
	for t in threads:
		t.start()
	for t in threads:
		t.join(timeout=300)

	summary = {
		"results": results,
		"payment_entries": frappe.get_all(
			"Payment Entry", filters={"custom_transport_booking": booking, "docstatus": 1}, pluck="name"
		),
		"sales_invoices": frappe.get_all(
			"Sales Invoice", filters={"custom_transport_booking": booking, "docstatus": 1}, pluck="name"
		),
		"tickets": frappe.get_all("Transport Ticket", filters={"booking": booking}, pluck="name"),
	}
	print(summary)
	return summary
