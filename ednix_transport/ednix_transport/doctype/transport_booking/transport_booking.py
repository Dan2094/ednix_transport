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

		if flt(self.service_charge):
			frappe.throw(_("Service charges are not supported in this release and must be 0."))

		self.passenger_count = len(self.passengers)
		self.recalculate_totals()

	def recalculate_totals(self):
		precision = get_currency_precision(self.currency)
		subtotal = sum(flt(s.fare) for s in self.seats)
		discount = sum(flt(s.discount) for s in self.seats)
		tax = sum(flt(s.tax_amount) for s in self.seats)

		self.subtotal = flt(subtotal, precision)
		self.discount_amount = flt(discount, precision)
		self.tax_amount = flt(tax, precision)
		self.grand_total = flt(subtotal - discount + tax + flt(self.service_charge), precision)
		self.outstanding_amount = max(
			0.0,
			flt(self.grand_total - flt(self.cancelled_amount) - flt(self.paid_amount), precision),
		)
