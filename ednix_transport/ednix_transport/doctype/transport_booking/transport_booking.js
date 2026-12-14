frappe.ui.form.on("Transport Booking", {
	refresh(frm) {
		const awaiting = frm.doc.booking_status === "Pending Payment" && frm.doc.payment_status !== "Paid";
		if (frm.is_new() || !awaiting) return;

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
