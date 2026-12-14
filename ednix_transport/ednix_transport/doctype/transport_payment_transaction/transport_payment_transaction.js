frappe.ui.form.on("Transport Payment Transaction", {
	refresh(frm) {
		const mobile = ["MTN Mobile Money", "Orange Money"].includes(frm.doc.payment_method);
		const open = ["Initiated", "Pending", "Expired", "Successful"].includes(frm.doc.payment_status);
		if (frm.is_new() || !mobile || !open || !frm.doc.provider_reference) return;

		frm.add_custom_button(__("Check Status with Provider"), () => {
			frappe
				.call({
					method: "ednix_transport.api.payments.check_transaction_status",
					args: { transaction: frm.doc.name },
					freeze: true,
				})
				.then(() => frm.reload_doc());
		});

		if (frm.doc.needs_review) {
			frm.dashboard.set_headline_alert(
				__("Money was received but the booking was not confirmed automatically. See Failure Reason."),
				"red"
			);
		}
	},
});
