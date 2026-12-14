frappe.ui.form.on("Transport Booking", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (["Pending Payment", "Confirmed", "Partially Cancelled"].includes(frm.doc.booking_status)) {
			frm.add_custom_button(__("Cancel Booking"), () => ednix_cancel_booking(frm));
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
			filters: { booking: frm.doc.name, ticket_status: ["!=", "Cancelled"] },
			fields: ["name", "passenger_name", "seat_number", "total_amount"],
			order_by: "seat_number asc",
		})
		.then((tickets) => {
			const fields = [];
			if (!pending) {
				fields.push({
					fieldname: "tickets",
					label: __("Tickets to cancel"),
					fieldtype: "MultiCheck",
					reqd: 1,
					options: tickets.map((t) => ({
						label: `${t.seat_number} · ${t.passenger_name} · ${format_currency(t.total_amount, frm.doc.currency)}`,
						value: t.name,
						checked: 1,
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
						dialog.fields_dict.quote.$wrapper.html(
							`<p>${__("Refund {0}%: {1} credited, {2} retained.", [
								q.refund_percent,
								format_currency(q.refund_amount, q.currency),
								format_currency(q.retained_amount, q.currency),
							])}</p>`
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
