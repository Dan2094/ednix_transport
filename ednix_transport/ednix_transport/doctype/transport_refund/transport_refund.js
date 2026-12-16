frappe.ui.form.on("Transport Refund", {
	refresh(frm) {
		if (frm.doc.status === "Pending") {
			frm.dashboard.set_headline(
				__("{0} to pay back to the customer. Pay it out, then record it here.", [
					format_currency(frm.doc.refund_amount, frm.doc.currency),
				]),
				"orange"
			);
			frm.add_custom_button(__("Mark as Paid"), () => {
				frappe.prompt(
					[
						{
							fieldname: "payout_method",
							label: __("Paid Out By"),
							fieldtype: "Select",
							options: ["MTN Mobile Money", "Orange Money", "Agency Cash", "Bank Transfer", "Bank Card"],
							default: frm.doc.payout_method,
							reqd: 1,
						},
						{
							fieldname: "payout_reference",
							label: __("Payout Reference"),
							fieldtype: "Data",
							reqd: 1,
							description: __("Provider transaction ID, receipt number or bank reference."),
						},
						{ fieldname: "posting_date", label: __("Date"), fieldtype: "Date", default: "Today", reqd: 1 },
					],
					(values) => {
						frappe
							.call({
								method: "ednix_transport.api.cancellations.mark_refund_paid",
								args: { refund: frm.doc.name, ...values },
								freeze: true,
							})
							.then(() => frm.reload_doc());
					},
					__("Record Refund Payout"),
					__("Post Payment")
				);
			});
		}
		if (frm.doc.status === "Pending" && frm.doc.saspay_payout_status !== "Pending") {
			frappe.db.get_single_value("Mobile Money Settings", "saspay_refund_payouts").then((on) => {
				if (!on) return;
				frm.add_custom_button(__("Send with SasPay"), () => {
					frappe.prompt(
						[
							{
								fieldname: "payout_method",
								label: __("Pay To"),
								fieldtype: "Select",
								options: ["MTN Mobile Money", "Orange Money"],
								default: ["MTN Mobile Money", "Orange Money"].includes(frm.doc.payout_method)
									? frm.doc.payout_method
									: "MTN Mobile Money",
								reqd: 1,
							},
							{
								fieldname: "phone",
								label: __("Mobile Number"),
								fieldtype: "Data",
								options: "Phone",
								default: frm.doc.payout_phone || frm.doc.customer_phone,
								reqd: 1,
							},
						],
						(values) => {
							frappe
								.call({
									method: "ednix_transport.api.cancellations.send_refund_with_saspay",
									args: { refund: frm.doc.name, ...values },
									freeze: true,
									freeze_message: __("Sending the refund through SasPay…"),
								})
								.then(() => frm.reload_doc());
						},
						__("Send {0} with SasPay", [format_currency(frm.doc.refund_amount, frm.doc.currency)]),
						__("Send")
					);
				});
			});
		}
		if (frm.doc.saspay_payout_status === "Pending") {
			frm.dashboard.set_headline(__("SasPay payout in progress. It is recorded here as soon as SasPay confirms it."), "blue");
			frm.add_custom_button(__("Check SasPay Payout"), () =>
				frappe
					.call({ method: "ednix_transport.api.cancellations.check_saspay_payout", args: { refund: frm.doc.name }, freeze: true })
					.then(() => frm.reload_doc())
			);
		}
	},
});
