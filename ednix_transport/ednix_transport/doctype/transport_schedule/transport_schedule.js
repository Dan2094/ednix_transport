frappe.ui.form.on("Transport Schedule", {
	travel_class(frm) {
		// VIP classes carry a hostess: show the field as soon as the class is chosen.
		if (!frm.doc.travel_class) return frm.set_value("is_vip", 0);
		frappe.db.get_value("Travel Class", frm.doc.travel_class, "is_vip").then((r) => {
			const vip = cint((r.message || {}).is_vip);
			frm.set_value("is_vip", vip);
			if (!vip) frm.set_value("hostess", null);
		});
	},
	setup(frm) {
		frm.set_query("hostess", () => ({ filters: { status: "Active" } }));
	},
	refresh(frm) {
		if (!frm.is_new()) {
			// Crew and passengers with their ID documents, for the driver and road checks.
			frm.add_custom_button(__("Print Manifest"), () => {
				const url =
					"/printview?doctype=" +
					encodeURIComponent(frm.doctype) +
					"&name=" +
					encodeURIComponent(frm.doc.name) +
					"&format=" +
					encodeURIComponent("Ednix Trip Manifest") +
					"&no_letterhead=1&trigger_print=1";
				window.open(frappe.urllib.get_full_url(url));
			});
		}
		if (frm.is_new() ||["Boarding", "Departed", "Completed"].includes(frm.doc.status)) return;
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
