import frappe
from frappe import _
from frappe.model.document import Document


class BusSeatConfiguration(Document):
	def validate(self):
		seen_numbers = set()
		seen_coords = set()
		sellable_count = 0

		for row in self.seats:
			seat_num = (row.seat_number or "").strip().upper()
			if not seat_num:
				frappe.throw(_("Row {0}: Seat Number is required.").format(row.idx))
			row.seat_number = seat_num

			if seat_num in seen_numbers:
				frappe.throw(_("Duplicate Seat Number '{0}' in seat configuration.").format(seat_num))
			seen_numbers.add(seat_num)

			if not (1 <= (row.seat_row or 0) <= (self.grid_rows or 0)) or not (
				1 <= (row.seat_column or 0) <= (self.grid_columns or 0)
			):
				frappe.throw(
					_("Seat '{0}' at ({1}, {2}) is outside the {3} x {4} grid.").format(
						seat_num, row.seat_row, row.seat_column, self.grid_rows, self.grid_columns
					)
				)

			coord = (row.seat_row, row.seat_column)
			if coord in seen_coords:
				frappe.throw(
					_("Duplicate grid coordinate ({0}, {1}) for seat '{2}'.").format(
						row.seat_row, row.seat_column, seat_num
					)
				)
			seen_coords.add(coord)

			if (row.additional_price or 0) < 0:
				frappe.throw(_("Seat '{0}': Additional Seat Charge cannot be negative.").format(seat_num))

			if row.is_available_for_sale:
				sellable_count += 1

		self.total_seats = sellable_count
		if self.total_seats <= 0:
			frappe.throw(_("Seat configuration must contain at least one sellable seat."))
