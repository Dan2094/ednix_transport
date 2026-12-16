frappe.ui.form.on("Transport Booking", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (["Pending Payment", "Confirmed", "Partially Cancelled"].includes(frm.doc.booking_status)) {
			frm.add_custom_button(__("Cancel Booking"), () => ednix_cancel_booking(frm));
		}
		if (
			frm.doc.journey_type === "Round Trip" &&
			["Confirmed", "Partially Cancelled"].includes(frm.doc.booking_status)
		) {
			frm.add_custom_button(__("Book Return"), () => ednix_book_return(frm));
		}
		const awaiting = frm.doc.booking_status === "Pending Payment" && frm.doc.payment_status !== "Paid";
		if (!awaiting) return;

		frm.add_custom_button(__("Record Agency Payment"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Take payment at the counter"),
				fields: [
					{
						fieldname: "payment_method",
						label: __("Paid By"),
						fieldtype: "Select",
						options: ["Agency Cash", "Bank Card", "Bank Transfer"],
						default: "Agency Cash",
						reqd: 1,
					},
					{
						fieldname: "reference",
						label: __("Receipt / Transfer Reference"),
						fieldtype: "Data",
						description: __("Optional for cash."),
					},
					{
						fieldname: "amount_note",
						fieldtype: "HTML",
						options: `<p><b>${__("Collect")}: ${format_currency(
							frm.doc.outstanding_amount || frm.doc.grand_total,
							frm.doc.currency
						)}</b></p>`,
					},
				],
				primary_action_label: __("Confirm Payment and Issue Tickets"),
				primary_action(values) {
					frappe
						.call({
							method: "ednix_transport.api.agency.record_agency_payment",
							args: { booking: frm.doc.name, ...values },
							freeze: true,
							freeze_message: __("Issuing tickets..."),
						})
						.then(() => {
							dialog.hide();
							frappe.show_alert({ message: __("Paid. Tickets issued."), indicator: "green" });
							frm.reload_doc();
						});
				},
			});
			dialog.show();
		});

		frm.add_custom_button(__("Request Mobile Money"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Send payment prompt to customer's phone"),
				fields: [
					{
						fieldname: "payment_method",
						label: __("Provider"),
						fieldtype: "Select",
						options: ["MTN Mobile Money", "Orange Money"],
						reqd: 1,
					},
					{
						fieldname: "payer_phone",
						label: __("Payer Phone"),
						fieldtype: "Data",
						options: "Phone",
						default: frm.doc.customer_phone,
						reqd: 1,
					},
					{
						fieldname: "amount_note",
						fieldtype: "HTML",
						options: `<p class="text-muted">${__("Amount")}: ${format_currency(
							frm.doc.outstanding_amount,
							frm.doc.currency
						)}</p>`,
					},
				],
				primary_action_label: __("Send"),
				primary_action(values) {
					frappe
						.call({
							method: "ednix_transport.api.payments.request_payment_for_booking",
							args: { booking: frm.doc.name, ...values },
							freeze: true,
							freeze_message: __("Contacting provider..."),
						})
						.then((r) => {
							dialog.hide();
							const tx = r.message;
							frappe.show_alert({
								message: __("Payment {0}: {1}", [tx.transaction_reference, tx.payment_status]),
								indicator: tx.payment_status === "Failed" ? "red" : "blue",
							});
							if (tx.checkout_url && /^https:\/\//.test(tx.checkout_url)) {
								// SasPay sends some operators (Orange Money) to a payment page, not a phone prompt.
								frappe.msgprint({
									title: __("Payment page"),
									message: `<p>${__("No prompt is sent to the phone for this payment. Send this link to the customer, or open it with them:")}</p>
										<p><a href="${encodeURI(tx.checkout_url)}" target="_blank" rel="noopener">${frappe.utils.escape_html(tx.checkout_url)}</a></p>`,
								});
							}
							frm.reload_doc();
						});
				},
			});
			dialog.show();
		});
	},
});

function ednix_cancel_booking(frm) {
	const pending = frm.doc.booking_status === "Pending Payment";
	frappe.db
		.get_list("Transport Ticket", {
			filters: { booking: frm.doc.name, ticket_status: ["in", ["Issued", "Open"]] },
			fields: ["name", "leg", "passenger_name", "seat_number", "schedule", "ticket_status", "total_amount"],
			order_by: "leg asc, seat_number asc",
		})
		.then(async (tickets) => {
			// Pre-select what can still be cancelled (e.g. only the return once the outbound has left).
			let cancellable = null;
			if (!pending) {
				try {
					const q = await frappe.call({
						method: "ednix_transport.api.cancellations.quote_cancellation",
						args: { booking: frm.doc.name },
					});
					cancellable = new Set(q.message.tickets.map((t) => t.ticket));
				} catch (e) {
					cancellable = new Set();
				}
			}
			const fields = [];
			if (!pending) {
				fields.push({
					fieldname: "tickets",
					label: __("Tickets to cancel"),
					fieldtype: "MultiCheck",
					reqd: 1,
					options: tickets.map((t) => ({
						label: [
							t.leg === "Return" ? __("Return") : null,
							t.ticket_status === "Open" ? __("Open return") : t.seat_number,
							t.schedule,
							t.passenger_name,
							format_currency(t.total_amount, frm.doc.currency),
						]
							.filter(Boolean)
							.join(" · "),
						value: t.name,
						checked: cancellable && cancellable.has(t.name) ? 1 : 0,
					})),
				});
				fields.push({
					fieldname: "refund_percent",
					label: __("Override Refund % (managers only)"),
					fieldtype: "Percent",
					description: __("Leave empty to apply the refund policy."),
				});
			}
			fields.push({ fieldname: "reason", label: __("Reason"), fieldtype: "Small Text", reqd: 1 });
			fields.push({ fieldname: "quote", fieldtype: "HTML" });

			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Booking {0}", [frm.doc.name]),
				fields,
				primary_action_label: __("Cancel Booking"),
				primary_action(values) {
					const args = { booking: frm.doc.name, reason: values.reason };
					if (!pending) {
						args.tickets = JSON.stringify(values.tickets);
						if (values.refund_percent !== undefined && values.refund_percent !== null && values.refund_percent !== "") {
							args.refund_percent = values.refund_percent;
						}
					}
					frappe
						.call({
							method: "ednix_transport.api.cancellations.cancel_booking",
							args,
							freeze: true,
						})
						.then((r) => {
							dialog.hide();
							const res = r.message;
							frappe.show_alert({
								message: res.refund
									? __("Cancelled. Refund {0}: {1} to pay back.", [
											res.refund,
											format_currency(res.refund_amount, frm.doc.currency),
									  ])
									: __("Booking cancelled."),
								indicator: "green",
							});
							frm.reload_doc();
						});
				},
			});

			const show_quote = () => {
				if (pending) {
					dialog.fields_dict.quote.$wrapper.html(
						`<p class="text-muted">${__("Not paid yet: the seats are released, nothing is refunded.")}</p>`
					);
					return;
				}
				const values = dialog.get_values(true);
				if (!values.tickets || !values.tickets.length) return;
				const args = { booking: frm.doc.name, tickets: JSON.stringify(values.tickets) };
				if (values.refund_percent !== undefined && values.refund_percent !== null && values.refund_percent !== "") {
					args.refund_percent = values.refund_percent;
				}
				frappe
					.call({ method: "ednix_transport.api.cancellations.quote_cancellation", args })
					.then((r) => {
						const q = r.message;
						const per_ticket =
							q.refund_percent === null || q.refund_percent === undefined
								? `<ul>${q.tickets
										.map(
											(t) =>
												`<li>${frappe.utils.escape_html(t.ticket)} (${__(t.leg)}): ${t.refund_percent}% = ${format_currency(
													t.refund_amount,
													q.currency
												)}</li>`
										)
										.join("")}</ul>`
								: "";
						dialog.fields_dict.quote.$wrapper.html(
							`<p>${__("Refund {0}: {1} credited, {2} retained.", [
								q.refund_percent === null || q.refund_percent === undefined
									? __("per ticket")
									: `${q.refund_percent}%`,
								format_currency(q.refund_amount, q.currency),
								format_currency(q.retained_amount, q.currency),
							])}</p>${per_ticket}`
						);
					});
			};
			dialog.show();
			show_quote();
			if (!pending) {
				dialog.fields_dict.refund_percent.$input.on("change", show_quote);
				dialog.fields_dict.tickets.$wrapper.on("change", "input", show_quote);
			}
		});
}

function ednix_book_return(frm) {
	frappe
		.call({ method: "ednix_transport.api.agency.return_status", args: { booking: frm.doc.name } })
		.then((r) => {
			const info = r.message;
			if (!info.tickets.length) {
				frappe.msgprint(
					__(
						"No return ticket can be booked or changed: returns must be booked at least {0} hours before departure.",
						[info.cutoff_hours]
					)
				);
				return;
			}
			const state = { trip: null, seats: [] };
			const dialog = new frappe.ui.Dialog({
				title: __("Book Return {0} → {1}", [info.from_city, info.to_city]),
				size: "large",
				fields: [
					{
						fieldname: "info",
						fieldtype: "HTML",
						options: `<p class="text-muted">${__(
							"Trips leaving from {0} and at least {1} hours from now. Valid until {2}.",
							[
								frappe.datetime.str_to_user(info.earliest_departure),
								info.cutoff_hours,
								info.valid_until ? frappe.datetime.str_to_user(info.valid_until) : "—",
							]
						)}</p>`,
					},
					{
						fieldname: "tickets",
						label: __("Return tickets"),
						fieldtype: "MultiCheck",
						reqd: 1,
						options: info.tickets.map((t) => ({
							label: `${t.passenger_name} · ${
								t.ticket_status === "Open" ? __("Open") : `${t.schedule} / ${t.seat_number}`
							}`,
							value: t.name,
							checked: 1,
						})),
						onchange: () => paintSeats(),
					},
					{
						fieldname: "date",
						label: __("Return Date"),
						fieldtype: "Date",
						reqd: 1,
						default: info.earliest_departure.slice(0, 10),
						onchange: () => loadTrips(),
					},
					{ fieldname: "trips", label: __("Return Trip"), fieldtype: "HTML" },
					{ fieldname: "seat_map", label: __("Seats"), fieldtype: "HTML" },
				],
				primary_action_label: __("Book Return"),
				primary_action(values) {
					const count = (values.tickets || []).length;
					if (!state.trip) return frappe.msgprint(__("Choose the return trip."));
					if (state.seats.length !== count) {
						return frappe.msgprint(__("Choose {0} seat(s), one per return ticket.", [count]));
					}
					frappe
						.call({
							method: "ednix_transport.api.agency.book_return",
							args: {
								booking: frm.doc.name,
								schedule: state.trip,
								seat_numbers: JSON.stringify(state.seats),
								tickets: JSON.stringify(values.tickets),
							},
							freeze: true,
						})
						.then(() => {
							dialog.hide();
							frappe.show_alert({ message: __("Return booked."), indicator: "green" });
							frm.reload_doc();
						});
				},
			});
			const wrap = (name) => dialog.fields_dict[name].$wrapper;
			const ticketCount = () => (dialog.get_value("tickets") || []).length;

			function loadTrips() {
				const date = dialog.get_value("date");
				state.trip = null;
				state.seats = [];
				wrap("seat_map").empty();
				if (!date) return;
				wrap("trips").html(`<p class="text-muted">${__("Loading...")}</p>`);
				frappe
					.call({
						method: "ednix_transport.api.agency.return_trips",
						args: { booking: frm.doc.name, date },
						type: "GET",
					})
					.then((res) => {
						const trips = res.message.trips || [];
						if (!trips.length) {
							wrap("trips").html(
								`<p class="text-muted">${__("No return trip on this day. Try another date.")}</p>`
							);
							return;
						}
						wrap("trips").html(
							`<div class="edx-ret-trips">${trips
								.map(
									(t) => `<button type="button" class="btn btn-default btn-sm edx-ret-trip" data-trip="${frappe.utils.escape_html(t.name)}">
								<b>${frappe.utils.escape_html(t.departure_time)}</b> → ${frappe.utils.escape_html(t.arrival_time)}
								· ${frappe.utils.escape_html(t.from_terminal || "")} · ${frappe.utils.escape_html(t.name)}
								· ${__("{0} seats", [t.seats_left])}</button>`
								)
								.join("")}</div>`
						);
						wrap("trips")
							.find(".edx-ret-trip")
							.on("click", function () {
								wrap("trips").find(".edx-ret-trip").removeClass("btn-primary").addClass("btn-default");
								$(this).removeClass("btn-default").addClass("btn-primary");
								state.trip = this.dataset.trip;
								state.seats = [];
								loadSeats();
							});
					});
			}

			function loadSeats() {
				wrap("seat_map").html(`<p class="text-muted">${__("Loading...")}</p>`);
				frappe
					.call({
						method: "ednix_transport.api.agency.return_seat_map",
						args: { booking: frm.doc.name, schedule: state.trip },
						type: "GET",
					})
					.then((res) => {
						state.map = res.message;
						state.seats = state.map.seats.filter((s) => s.mine).map((s) => s.seat_number);
						paintSeats();
					});
			}

			function paintSeats() {
				const map = state.map;
				if (!map || !state.trip) return;
				const byPos = new Map(map.seats.map((s) => [`${s.row_number}-${s.column_number}`, s]));
				let cells = "";
				for (let r = 1; r <= map.rows; r++) {
					for (let c = 1; c <= map.columns; c++) {
						const s = byPos.get(`${r}-${c}`);
						if (!s) {
							cells += "<span></span>";
							continue;
						}
						const free = s.status === "Available";
						const on = state.seats.includes(s.seat_number);
						cells += `<button type="button" class="edx-seat ${on ? "on" : ""}" data-seat="${frappe.utils.escape_html(
							s.seat_number
						)}" ${free ? "" : "disabled"}>${frappe.utils.escape_html(s.seat_number)}</button>`;
					}
				}
				const free = map.seats.filter((s) => s.status === "Available").length;
				wrap("seat_map").html(`
					<style>
						.edx-ret-trips { display: grid; gap: 6px; }
						.edx-ret-trips .btn { text-align: left; white-space: normal; }
						.edx-seats { display: grid; grid-template-columns: repeat(${map.columns}, 44px); gap: 6px; margin-top: 6px; }
						.edx-seat { height: 40px; border-radius: 8px; border: 1.5px solid var(--border-color); background: var(--card-bg); font-weight: 600; font-size: 12px; }
						.edx-seat:hover:not([disabled]) { border-color: var(--primary); }
						.edx-seat.on { background: var(--primary); border-color: var(--primary); color: #fff; }
						.edx-seat[disabled] { background: var(--gray-200); color: var(--gray-500); cursor: not-allowed; }
					</style>
					<p class="text-muted">${
						free
							? __("Click {0} free seat(s), one per return ticket. Selected: {1}", [
									ticketCount(),
									state.seats.join(", ") || "—",
							  ])
							: __("No seat on this trip is covered by the return ticket (same class and fare). Choose another trip.")
					}</p>
					<div class="edx-seats">${cells}</div>`);
				wrap("seat_map")
					.find(".edx-seat")
					.on("click", function () {
						const seat = this.dataset.seat;
						if (state.seats.includes(seat)) state.seats = state.seats.filter((x) => x !== seat);
						else if (state.seats.length < ticketCount()) state.seats.push(seat);
						else if (ticketCount() === 1) state.seats = [seat];
						else return frappe.show_alert({ message: __("Choose {0} seat(s), one per return ticket.", [ticketCount()]), indicator: "orange" });
						paintSeats();
					});
			}

			dialog.show();
			loadTrips();
		});
}
