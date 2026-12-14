app_name = "ednix_transport"
app_title = "Ednix Transport"
app_publisher = "Daniel Corporation Solutions"
app_description = "Smart Intercity Bus Booking, Ticketing & Transport Management for ERPNext v15"
app_email = "info@dan-corp.io"
app_license = "MIT"

required_apps = ["erpnext"]

app_logo_url = "/assets/ednix_transport/images/ednix-transport-logo.svg"

add_to_apps_screen = [
	{
		"name": "ednix_transport",
		"logo": "/assets/ednix_transport/images/ednix-transport-logo.svg",
		"title": "Ednix Transport",
		"route": "/app/ednix-transport",
		"has_permission": "ednix_transport.utils.check_app_permission",
	}
]

after_install = "ednix_transport.setup.install.after_install"
after_migrate = "ednix_transport.setup.install.after_migrate"

scheduler_events = {
	"cron": {
		"*/2 * * * *": [
			"ednix_transport.booking.seat_locking.release_expired_holds",
			"ednix_transport.payments.gateway.poll_open_transactions",
		],
		"*/5 * * * *": [
			"ednix_transport.booking.reservation_engine.expire_unpaid_bookings",
		],
	},
}

doc_events = {
	"Sales Invoice": {
		"on_cancel": "ednix_transport.accounting.sales_invoice.on_sales_invoice_cancel",
	},
	"Payment Entry": {
		"on_cancel": "ednix_transport.accounting.payment_entry.on_payment_entry_cancel",
	},
	"Journal Entry": {
		"on_cancel": "ednix_transport.accounting.revenue_recognition.on_journal_entry_cancel",
	},
}
