frappe.ui.form.on("Transport Schedule", {
	refresh(frm) {
		if (frm.is_new() || ["Boarding", "Departed", "Completed"].includes(frm.doc.status)) return;
		frm.add_custom_button(
			frm.doc.status === "Cancelled" ? __("Retry Trip Cancellation") : __("Cancel Trip"),
			() => {
				frappe.prompt(
					[{ fieldname: "reason", label: __("Reason"), fieldtype: "Small Text", reqd: 1 }],
					(values) => {
						frappe
							.call({
								method: "ednix_transport.api.cancellations.cancel_trip",
								args: { schedule: frm.doc.name, reason: values.reason },
								freeze: true,
								freeze_message: __("Cancelling bookings..."),
							})
							.then((r) => {
								const res = r.message;
								frappe.msgprint(
									__("{0} booking(s) cancelled with a full refund, {1} failed.", [
										res.cancelled.length,
										res.failed.length,
									]) +
										(res.failed.length
											? "<br>" + res.failed.map((f) => `${f.booking}: ${f.error}`).join("<br>")
											: "")
								);
								frm.reload_doc();
							});
					},
					__("Cancel the trip and refund every passenger in full?"),
					__("Cancel Trip")
				);
			},
			__("Actions")
		);
	},
});
