import frappe

from ednix_transport.setup.install import setup_custom_fields


def execute():
	"""Every ticket is now its own Sales Invoice."""
	setup_custom_fields()
	frappe.db.sql("UPDATE `tabTransport Accounting Settings` SET invoice_mode = 'Per Ticket'")
	# Link the invoices already made for a single ticket back to that ticket.
	frappe.db.sql(
		"""
		UPDATE `tabSales Invoice` si
		JOIN (
			SELECT parent, MIN(custom_transport_ticket) AS ticket
			FROM `tabSales Invoice Item`
			WHERE custom_transport_ticket IS NOT NULL AND custom_transport_ticket != ''
			GROUP BY parent
			HAVING COUNT(*) = 1
		) one ON one.parent = si.name
		SET si.custom_transport_ticket = one.ticket
		WHERE IFNULL(si.custom_transport_ticket, '') = ''
		"""
	)
