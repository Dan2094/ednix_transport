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
	},
});
