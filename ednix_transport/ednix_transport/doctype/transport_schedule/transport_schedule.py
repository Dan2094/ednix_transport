import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_datetime, getdate

CLOSED_STATUSES = ("Cancelled", "Completed")


def is_vip_class(travel_class: str) -> bool:
	return bool(frappe.db.get_value("Travel Class", travel_class, "is_vip"))


class TransportSchedule(Document):
	def validate(self):
		self.populate_terminals_from_route()
		self.validate_company_links()
		self.validate_datetimes()
		self.validate_bus_and_driver()
		self.validate_hostess()
		self.validate_fares()
		self.validate_inventory_dependent_changes()

	def on_update(self):
		if self.fares_changed():
			self.refresh_available_seat_fares()

		if self.has_value_changed("status") and self.status == "Completed":
			from ednix_transport.accounting.revenue_recognition import recognize_revenue_for_schedule

			recognize_revenue_for_schedule(self.name)

	def populate_terminals_from_route(self):
		if not self.route:
			return
		route = frappe.get_cached_doc("Transport Route", self.route)
		if not route.enabled:
			frappe.throw(_("Route {0} is disabled.").format(self.route))
		if route.company != self.company:
			frappe.throw(_("Route {0} belongs to company {1}.").format(self.route, route.company))
		if not self.departure_terminal:
			self.departure_terminal = route.origin_terminal
		if not self.destination_terminal:
			self.destination_terminal = route.destination_terminal

	def validate_company_links(self):
		tc_company = frappe.db.get_value("Transport Company", self.transport_company, "company")
		if tc_company != self.company:
			frappe.throw(
				_("Transport Company {0} does not belong to company {1}.").format(
					self.transport_company, self.company
				)
			)
		branch_company = frappe.db.get_value("Transport Branch", self.branch, "company")
		if branch_company != self.company:
			frappe.throw(_("Branch {0} does not belong to company {1}.").format(self.branch, self.company))

	def validate_datetimes(self):
		dep = get_datetime(self.departure_datetime)
		arr = get_datetime(self.estimated_arrival_datetime)
		if arr <= dep:
			frappe.throw(_("Estimated Arrival Datetime must be strictly after Departure Datetime."))
		if self.booking_close_datetime and get_datetime(self.booking_close_datetime) > dep:
			frappe.throw(_("Booking Close Datetime cannot be after the departure."))

	def validate_bus_and_driver(self):
		bus = frappe.get_doc("Transport Bus", self.bus)
		if self.status not in CLOSED_STATUSES:
			if bus.status in ("Maintenance", "Inactive"):
				frappe.throw(
					_("Bus {0} is currently '{1}' and cannot be scheduled.").format(bus.name, bus.status)
				)
			if bus.company != self.company:
				frappe.throw(_("Bus {0} belongs to company {1}.").format(bus.name, bus.company))

			dep_date = getdate(self.departure_datetime)
			for label, expiry in (
				(_("insurance"), bus.insurance_expiry),
				(_("technical inspection"), bus.inspection_expiry),
			):
				if expiry and getdate(expiry) < dep_date:
					frappe.throw(_("Bus {0} {1} expires before the departure date.").format(bus.name, label))

			for role, driver in ((_("Driver"), self.driver), (_("Assistant"), self.assistant)):
				if not driver:
					continue
				drv = frappe.db.get_value(
					"Transport Driver", driver, ["status", "license_expiry"], as_dict=True
				)
				if drv.status != "Active":
					frappe.throw(_("{0} {1} is not Active.").format(role, driver))
				if role == _("Driver") and drv.license_expiry and getdate(drv.license_expiry) < dep_date:
					frappe.throw(_("Driver {0}'s licence expires before the departure date.").format(driver))

			if self.assistant and self.assistant == self.driver:
				frappe.throw(_("Driver and Assistant must be different people."))

			self.check_overlap("bus", self.bus, _("Bus"))
			for crew in filter(None, (self.driver, self.assistant)):
				self.check_overlap_crew(crew)

		if self.is_new():
			self.total_capacity = bus.capacity

	def validate_hostess(self):
		"""VIP trips (travel class marked VIP) carry a hostess; other trips have none."""
		self.is_vip = 1 if self.travel_class and is_vip_class(self.travel_class) else 0
		if not self.is_vip:
			self.hostess = None
			return
		if self.status in CLOSED_STATUSES:
			return
		if not self.hostess:
			frappe.throw(
				_("{0} is a VIP class: choose the trip's Hostess.").format(self.travel_class),
				title=_("Hostess required"),
			)
		if frappe.db.get_value("Transport Hostess", self.hostess, "status") != "Active":
			frappe.throw(_("Hostess {0} is not Active.").format(self.hostess))
		self.check_overlap("hostess", self.hostess, _("Hostess"))

	def check_overlap(self, fieldname, value, label):
		conflicts = frappe.db.sql(
			f"""
			SELECT name FROM `tabTransport Schedule`
			WHERE `{fieldname}` = %(value)s
			  AND name != %(name)s
			  AND status NOT IN ('Cancelled', 'Completed')
			  AND departure_datetime < %(arr)s
			  AND estimated_arrival_datetime > %(dep)s
			LIMIT 1
			""",
			{
				"value": value,
				"name": self.name or "",
				"arr": self.estimated_arrival_datetime,
				"dep": self.departure_datetime,
			},
		)
		if conflicts:
			frappe.throw(
				_("{0} {1} is already assigned to overlapping schedule {2}.").format(
					label, value, conflicts[0][0]
				)
			)

	def check_overlap_crew(self, crew):
		conflicts = frappe.db.sql(
			"""
			SELECT name FROM `tabTransport Schedule`
			WHERE (driver = %(crew)s OR assistant = %(crew)s)
			  AND name != %(name)s
			  AND status NOT IN ('Cancelled', 'Completed')
			  AND departure_datetime < %(arr)s
			  AND estimated_arrival_datetime > %(dep)s
			LIMIT 1
			""",
			{
				"crew": crew,
				"name": self.name or "",
				"arr": self.estimated_arrival_datetime,
				"dep": self.departure_datetime,
			},
		)
		if conflicts:
			frappe.throw(
				_("Crew member {0} is already assigned to overlapping schedule {1}.").format(
					crew, conflicts[0][0]
				)
			)

	def validate_fares(self):
		if not self.fares:
			frappe.throw(_("At least one Schedule Fare row is required."))
		seen = set()
		currencies = set()
		for fare_row in self.fares:
			if (fare_row.fare or 0) <= 0:
				frappe.throw(_("Fare for class {0} must be greater than 0.").format(fare_row.travel_class))
			if fare_row.travel_class in seen:
				frappe.throw(
					_("Travel class {0} appears more than once in Fares.").format(fare_row.travel_class)
				)
			seen.add(fare_row.travel_class)
			currencies.add(fare_row.currency)
		if len(currencies) > 1:
			frappe.throw(_("All fares on a schedule must use the same currency."))
		if self.travel_class not in seen:
			frappe.throw(
				_("Fares must include the schedule's default travel class {0}.").format(self.travel_class)
			)

	def fares_changed(self):
		before = self.get_doc_before_save()
		if not before:
			return False

		def signature(doc):
			return sorted((f.travel_class, flt(f.fare)) for f in doc.fares)

		return signature(before) != signature(self)

	def validate_inventory_dependent_changes(self):
		if self.is_new():
			return
		if self.has_value_changed("bus") and frappe.db.exists(
			"Schedule Seat Inventory", {"schedule": self.name}
		):
			frappe.throw(
				_(
					"The bus cannot be changed after seat inventory has been generated. Cancel this schedule and create a new one."
				)
			)

	def after_insert(self):
		self.generate_seat_inventory()

	def get_fare_for_class(self, travel_class):
		fare_map = {f.travel_class: flt(f.fare) for f in self.fares}
		return fare_map.get(travel_class, fare_map.get(self.travel_class))

	def generate_seat_inventory(self):
		"""Materialise authoritative Schedule Seat Inventory rows from the bus seat configuration."""
		if frappe.db.exists("Schedule Seat Inventory", {"schedule": self.name}):
			return

		bus = frappe.get_doc("Transport Bus", self.bus)
		seat_config = frappe.get_doc("Bus Seat Configuration", bus.seat_configuration)

		created = 0
		for seat in seat_config.seats:
			if not seat.is_available_for_sale:
				continue
			seat_class = seat.seat_class or self.travel_class
			inv = frappe.new_doc("Schedule Seat Inventory")
			inv.schedule = self.name
			inv.bus = self.bus
			inv.seat_number = seat.seat_number
			inv.seat_class = seat_class
			inv.fare = flt(self.get_fare_for_class(seat_class)) + flt(seat.additional_price)
			inv.status = "Available"
			inv.insert(ignore_permissions=True)
			created += 1

		self.db_set({"total_capacity": created, "available_seats": created}, update_modified=False)

	def refresh_available_seat_fares(self):
		"""Re-price seats that are still Available after a fare change; held/sold seats keep their price."""
		bus = frappe.get_doc("Transport Bus", self.bus)
		seat_config = frappe.get_doc("Bus Seat Configuration", bus.seat_configuration)
		surcharge = {s.seat_number: flt(s.additional_price) for s in seat_config.seats}
		for inv in frappe.get_all(
			"Schedule Seat Inventory",
			filters={"schedule": self.name, "status": "Available"},
			fields=["name", "seat_number", "seat_class"],
		):
			new_fare = flt(self.get_fare_for_class(inv.seat_class)) + surcharge.get(inv.seat_number, 0)
			frappe.db.set_value("Schedule Seat Inventory", inv.name, "fare", new_fare, update_modified=False)

	def sync_available_seats(self):
		available = frappe.db.count(
			"Schedule Seat Inventory",
			filters={"schedule": self.name, "status": "Available"},
		)
		updates = {"available_seats": available}
		if available == 0 and self.status == "Open for Booking":
			updates["status"] = "Fully Booked"
		elif available > 0 and self.status == "Fully Booked":
			updates["status"] = "Open for Booking"
		self.db_set(updates, update_modified=False)
		return available
