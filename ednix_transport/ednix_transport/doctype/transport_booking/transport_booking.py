import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from ednix_transport.booking.fare_engine import get_currency_precision


class TransportBooking(Document):
	def validate(self):
		if not self.passengers:
			frappe.throw(_("At least one passenger is required."))
		if len(self.passengers) != len(self.seats):
			frappe.throw(
				_("Number of passengers ({0}) must match number of allocated seats ({1}).").format(
					len(self.passengers), len(self.seats)
				)
			)

		from ednix_transport.booking.reservation_engine import validate_passenger_id

		before = self.get_doc_before_save()
		old_ids = {
			p.name: (p.identification_type, p.identification_number)
			for p in (before.passengers if before else [])
		}
		for pax in self.passengers:
			# New bookings, and any ID document edited later, must meet the format rules.
			if old_ids.get(pax.name) != (pax.identification_type, pax.identification_number):
				pax.identification_type, pax.identification_number = validate_passenger_id(
					pax.identification_type, pax.identification_number, pax.passenger_number, pax.full_name
				)

		passenger_numbers = {p.passenger_number for p in self.passengers}
		seat_passenger_numbers = {s.passenger_number for s in self.seats}
		if len(passenger_numbers) != len(self.passengers) or passenger_numbers != seat_passenger_numbers:
			frappe.throw(_("Each passenger must be allocated exactly one seat."))

		seat_numbers = [s.seat_number for s in self.seats]
		if len(set(seat_numbers)) != len(seat_numbers):
			frappe.throw(_("A seat cannot be allocated twice in the same booking."))

		for seat in self.seats:
			if seat.schedule != self.schedule:
				frappe.throw(_("Seat {0} is not on the booking's schedule.").format(seat.seat_number))

		self.validate_return_legs()

		if flt(self.service_charge):
			frappe.throw(_("Service charges are not supported in this release and must be 0."))

		self.passenger_count = len(self.passengers)
		self.recalculate_totals()

	def validate_return_legs(self):
		legs = self.get("return_legs") or []
		if self.journey_type != "Round Trip":
			if legs:
				frappe.throw(_("Return legs are only allowed on a round trip."))
			self.return_mode = None
			return
		if self.return_mode not in ("Dated", "Open"):
			frappe.throw(_("A round trip needs a dated or an open return."))
		pax_numbers = {p.passenger_number for p in self.passengers}
		leg_numbers = [leg.passenger_number for leg in legs]
		if len(leg_numbers) != len(set(leg_numbers)) or set(leg_numbers) != pax_numbers:
			frappe.throw(_("Each passenger of a round trip must have exactly one return."))
		seats = [
			(leg.schedule, leg.seat_number) for leg in legs if leg.schedule and leg.status != "Cancelled"
		]
		if len(seats) != len(set(seats)):
			frappe.throw(_("A return seat cannot be allocated twice in the same booking."))

	def recalculate_totals(self):
		precision = get_currency_precision(self.currency)
		rows = list(self.seats) + list(self.get("return_legs") or [])
		subtotal = sum(flt(s.fare) for s in rows)
		discount = sum(flt(s.discount) for s in rows)
		tax = sum(flt(s.tax_amount) for s in rows)

		self.subtotal = flt(subtotal, precision)
		self.discount_amount = flt(discount, precision)
		self.tax_amount = flt(tax, precision)
		self.grand_total = flt(subtotal - discount + tax + flt(self.service_charge), precision)
		self.outstanding_amount = max(
			0.0,
			flt(self.grand_total - flt(self.cancelled_amount) - flt(self.paid_amount), precision),
		)
