import hashlib
import hmac
import json
import time
import uuid
from unittest.mock import patch
from urllib.parse import urlparse

import frappe
import requests
from frappe.utils import flt

from ednix_transport.booking.cancellation import cancel_booking
from ednix_transport.payments import gateway, payouts
from ednix_transport.payments.providers.saspay import SANDBOX_URL, verify_webhook_signature
from ednix_transport.tests.test_mobile_money import FakeResponse
from ednix_transport.tests.utils import TransportTestCase, _get_or_create_account

SECRET_KEY = "sk_test_ednix"
WEBHOOK_SECRET = "whsec_ednix"


class FakeSasPay:
	"""In-memory SasPay API (sandbox base URL); records every request."""

	def __init__(self):
		self.calls = []
		self.payments = {}  # id -> request body
		self.by_key = {}  # Idempotency-Key -> id
		self.status = "PENDING"
		self.payout_status = "PENDING"
		self.checkout_url = ""
		self.requested_amount = None
		self.fee = 0
		self.raise_on_softpay = None
		self.timeout_after_create = False
		self.payouts = {}

	def __call__(self, method, url, **kwargs):
		self.calls.append({"method": method, "url": url, **kwargs})
		assert url.startswith(SANDBOX_URL), url
		path = urlparse(url).path.replace("/api/v1", "", 1)
		key = (kwargs.get("headers") or {}).get("Idempotency-Key")

		if path == "/payments/softpay/" and method == "POST":
			if self.raise_on_softpay:
				err, self.raise_on_softpay = self.raise_on_softpay, None
				raise err
			if key in self.by_key:  # idempotent replay
				pid = self.by_key[key]
			else:
				pid = str(uuid.uuid4())
				self.by_key[key] = pid
				self.payments[pid] = kwargs["json"]
			if self.timeout_after_create:
				self.timeout_after_create = False
				raise requests.Timeout()
			return FakeResponse(
				201,
				{
					"success": True,
					"data": {
						"message": "Payment pushed successfully",
						"id": pid,
						"status": "PENDING",
						"checkout_url": self.checkout_url,
						"instructions": [],
					},
					"code": 201,
				},
			)
		if path.startswith("/payments/") and path.endswith("/verify/"):
			pid = path.split("/")[2]
			body = self.payments.get(pid)
			if not body:
				return FakeResponse(404, {"success": False, "error": {"code": "not_found", "message": "x"}})
			requested = flt(self.requested_amount if self.requested_amount is not None else body["amount"])
			return FakeResponse(
				200,
				{
					"success": True,
					"data": {
						"id": pid,
						"reference": "TXN-20261216-000001",
						"status": self.status,
						"requested_amount": f"{requested:.2f}",
						"net_amount": f"{requested - self.fee:.2f}",
						"fee_charge_mode": "DEDUCTED" if self.fee else "ADD_ON",
						"currency": body["currency"],
						"external_reference": f"PWP-{pid[:8]}",
					},
					"code": 200,
				},
			)
		if path.startswith("/transactions/") and method == "GET":
			pid = path.split("/")[2]
			return FakeResponse(
				200,
				{
					"success": True,
					"data": {
						"id": pid,
						"status": self.status,
						"attempts": [
							{"status": "FAILED", "error_code": "", "error_message": "Solde insuffisant"},
						],
						"status_logs": [{"to_status": "FAILED", "reason": "Refusé par l'opérateur"}],
					},
					"code": 200,
				},
			)
		if path == "/payouts/initialize/" and method == "POST":
			if key in self.by_key:
				pid = self.by_key[key]
			else:
				pid = str(uuid.uuid4())
				self.by_key[key] = pid
				self.payouts[pid] = kwargs["json"]
			return FakeResponse(
				201,
				{"success": True, "data": {"message": "Payout initialized", "id": pid}, "code": 201},
			)
		if path.startswith("/payouts/") and path.endswith("/verify/"):
			pid = path.split("/")[2]
			body = self.payouts[pid]
			return FakeResponse(
				200,
				{
					"success": True,
					"data": {
						"id": pid,
						"reference": "TXN-20261216-000777",
						"status": self.payout_status,
						"requested_amount": body["amount"],
						"currency": body["currency"],
						"external_reference": f"OUT-{pid[:8]}",
					},
					"code": 200,
				},
			)
		return FakeResponse(500, {"error": f"unexpected {method} {url}"})

	def last(self, method, fragment):
		return [c for c in self.calls if c["method"] == method and fragment in c["url"]][-1]

	def count(self, method, fragment):
		return len([c for c in self.calls if c["method"] == method and fragment in c["url"]])


def sign(body: bytes, timestamp=None, secret=WEBHOOK_SECRET):
	timestamp = str(int(timestamp if timestamp is not None else time.time()))
	signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
	return signature, timestamp


class TestSasPay(TransportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.saspay_account = _get_or_create_account(cls.company, "EDX SasPay Wallet", "Asset", "Bank")
		cls.fee_account = _get_or_create_account(cls.company, "EDX Gateway Fees", "Expense")
		tas = frappe.get_doc("Transport Accounting Settings", cls.company)
		tas.saspay_clearing_account = cls.saspay_account
		tas.gateway_fee_account = cls.fee_account
		tas.save(ignore_permissions=True)
		cls._configure()

	@classmethod
	def tearDownClass(cls):
		s = frappe.get_single("Mobile Money Settings")
		s.enable_saspay = 0
		s.save(ignore_permissions=True)
		frappe.db.commit()
		super().tearDownClass()

	@classmethod
	def _configure(cls, **overrides):
		s = frappe.get_single("Mobile Money Settings")
		s.callback_base_url = "https://booking.example.test"
		s.payment_timeout_minutes = 10
		s.enable_mtn = 0
		s.enable_orange = 0
		s.enable_saspay = 1
		s.saspay_environment = "Sandbox"
		s.saspay_secret_key = SECRET_KEY
		s.saspay_webhook_secret = WEBHOOK_SECRET
		s.saspay_default_email = "payments@ednix.example"
		s.saspay_route_mtn = 1
		s.saspay_route_orange = 1
		s.saspay_fee_mode = "Account Default"
		s.saspay_refund_payouts = 1
		s.update(overrides)
		s.save(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		self.fake = FakeSasPay()
		patcher = patch("requests.request", side_effect=self.fake)
		patcher.start()
		self.addCleanup(patcher.stop)
		frappe.cache.delete_value("ednix_transport:saspay_bad_signature_logged")

	def _pending_booking(self, seats=("1A",), phone="+237670000001", sched=None):
		sched = sched or self._create_schedule()
		_hold, booking = self._book(sched, seats=seats, phone=phone)
		return booking

	def _tx(self, result):
		return frappe.get_doc(
			"Transport Payment Transaction", {"transaction_reference": result["transaction_reference"]}
		)

	def _webhook(self, payment_id, event="transaction.success", **sign_kwargs):
		body = json.dumps({"event": event, "data": {"id": payment_id, "status": "SUCCESS"}}).encode()
		signature, timestamp = sign(body, **sign_kwargs)
		return gateway.handle_saspay_webhook(body, signature, timestamp)

	def test_mtn_through_saspay_confirmed_by_signed_webhook(self):
		booking = self._pending_booking(seats=("1A", "1B"))
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "670 00 00 01")
		self.assertEqual(result["payment_status"], "Pending")
		self.assertEqual(result["gateway"], "SasPay")
		self.assertIsNone(result["checkout_url"])

		call = self.fake.last("POST", "/payments/softpay/")
		tx = self._tx(result)
		self.assertEqual(call["headers"]["Authorization"], f"Bearer {SECRET_KEY}")
		self.assertEqual(call["headers"]["Idempotency-Key"], tx.idempotency_key)
		body = call["json"]
		self.assertEqual(body["network"], "mtn_cm")
		self.assertEqual((body["country"], body["currency"]), ("CM", booking.currency))
		self.assertEqual(body["amount"], f"{flt(booking.grand_total):.2f}")
		self.assertIsInstance(body["amount"], str)
		self.assertEqual(body["customer"]["phone"], "+237670000001")
		self.assertEqual(body["customer"]["email"], "payments@ednix.example")
		self.assertNotIn("fee_charge_mode", body)
		self.assertTrue(body["return_url"].endswith(f"/travel/manage?ref={booking.name}"))
		self.assertEqual(tx.gateway, "SasPay")
		self.assertTrue(tx.provider_reference)

		# Forged, stale and unsigned webhooks are ignored (HTTP 200, so SasPay's URL check
		# passes) without calling SasPay or changing anything.
		calls = len(self.fake.calls)
		body_bytes = json.dumps(
			{"event": "transaction.success", "data": {"id": tx.provider_reference}}
		).encode()
		for signature, timestamp in (
			(sign(body_bytes, secret="wrong")),
			(sign(body_bytes, timestamp=time.time() - 600)),
			(None, None),
		):
			self.assertEqual(
				gateway.handle_saspay_webhook(body_bytes, signature, timestamp), {"status": "ignored"}
			)
		self.assertEqual(len(self.fake.calls), calls)
		self.assertEqual(self._tx(result).payment_status, "Pending")
		self.assertTrue(frappe.db.exists("Error Log", {"method": "SasPay webhook signature does not match"}))
		self.assertEqual(self._webhook(str(uuid.uuid4()))["status"], "ignored")

		self.fake.status = "SUCCESS"
		self.assertEqual(self._webhook(tx.provider_reference)["transaction"], tx.name)
		tx.reload()
		booking.reload()
		self.assertEqual(tx.payment_status, "Successful")
		self.assertEqual(tx.provider_transaction_id, f"PWP-{tx.provider_reference[:8]}")
		self.assertEqual(booking.booking_status, "Confirmed")
		pe = frappe.get_doc("Payment Entry", tx.payment_entry)
		self.assertEqual(pe.paid_to, self.saspay_account)
		self.assertEqual(pe.mode_of_payment, "MTN Mobile Money")
		self.assertFalse(tx.fee_journal_entry)

		# A replayed webhook changes nothing.
		self._webhook(tx.provider_reference)
		self.assertEqual(
			frappe.db.count("Payment Entry", {"custom_payment_transaction": tx.name, "docstatus": 1}), 1
		)

	def test_orange_payment_page_and_failure(self):
		from ednix_transport.website.context import get_payment_options

		frappe.clear_document_cache("Mobile Money Settings", "Mobile Money Settings")
		self.assertEqual([o["value"] for o in get_payment_options()], ["mtn", "orange"])

		booking = self._pending_booking(phone="+237690000002")
		self.fake.checkout_url = "https://sandbox-checkout.saspay.me/checkout/abc"
		result = gateway.initiate_payment(booking.name, "Orange Money", "+237690000002")
		self.assertEqual(self.fake.last("POST", "/softpay/")["json"]["network"], "orange_cm")
		self.assertEqual(result["checkout_url"], self.fake.checkout_url)

		self.fake.status = "FAILED"
		after = gateway.refresh_status(self._tx(result).name)
		self.assertEqual(after["payment_status"], "Failed")
		self.assertEqual(after["message"], "FAILED: Solde insuffisant")
		# The customer gets a plain explanation; staff keep SasPay's reason on the transaction.
		self.assertEqual(after["failure_kind"], "insufficient_funds")
		self.assertIn("balance is not enough", after["customer_message"])
		self.assertIn("Orange Money", after["customer_message"])
		self.assertIsNone(after["checkout_url"])
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
		)

	def test_lost_answer_is_resent_with_the_same_idempotency_key(self):
		booking = self._pending_booking(phone="+237670000003")
		self.fake.raise_on_softpay = requests.Timeout()
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000003")
		tx = self._tx(result)
		self.assertEqual(tx.payment_status, "Initiated")
		self.assertFalse(tx.provider_reference)

		# The first request did not reach SasPay here; the resend creates exactly one payment.
		gateway.poll_open_transactions()
		tx.reload()
		self.assertEqual(tx.payment_status, "Pending")
		self.assertTrue(tx.provider_reference)
		keys = [c["headers"]["Idempotency-Key"] for c in self.fake.calls if "/softpay/" in c["url"]]
		self.assertEqual(keys, [tx.idempotency_key, tx.idempotency_key])

		self.assertEqual(len(self.fake.payments), 1)

		# The answer is lost after SasPay created the payment: the resend gets the same one.
		booking2 = self._pending_booking(
			seats=("1B",), phone="+237670000013", sched=frappe.get_doc("Transport Schedule", booking.schedule)
		)
		self.fake.timeout_after_create = True
		tx2 = self._tx(gateway.initiate_payment(booking2.name, "MTN Mobile Money", "+237670000013"))
		self.assertEqual(tx2.payment_status, "Initiated")
		gateway.refresh_status(tx2.name)
		tx2.reload()
		self.assertEqual(tx2.provider_reference, self.fake.by_key[tx2.idempotency_key])
		self.assertEqual(len(self.fake.payments), 2)

	def test_company_pays_fee_posts_a_fee_journal(self):
		self._configure(saspay_fee_mode="Company Pays Fees")
		try:
			booking = self._pending_booking(phone="+237670000004")
			result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000004")
			self.assertEqual(self.fake.last("POST", "/softpay/")["json"]["fee_charge_mode"], "DEDUCTED")
			self.fake.status = "SUCCESS"
			self.fake.fee = 140
			gateway.refresh_status(self._tx(result).name)
			tx = self._tx(result)
			self.assertEqual(tx.payment_status, "Successful")
			self.assertEqual(flt(tx.gateway_fee), 140)
			je = frappe.get_doc("Journal Entry", tx.fee_journal_entry)
			rows = {r.account: (flt(r.debit), flt(r.credit)) for r in je.accounts}
			self.assertEqual(rows[self.fee_account], (140, 0))
			self.assertEqual(rows[self.saspay_account], (0, 140))
		finally:
			self._configure()

	def test_underpaid_success_goes_to_review(self):
		booking = self._pending_booking(phone="+237670000005")
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000005")
		self.fake.status = "SUCCESS"
		self.fake.requested_amount = 100
		after = gateway.refresh_status(self._tx(result).name)
		self.assertEqual(after["payment_status"], "Under Review")
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
		)

	def test_refund_paid_out_through_saspay(self):
		booking = self._pending_booking(phone="+237670000006")
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000006")
		self.fake.status = "SUCCESS"
		gateway.refresh_status(self._tx(result).name)
		cancel = cancel_booking(booking.name, cancelled_by="Agent", refund_percent=100, reason="Test")
		refund = frappe.get_doc("Transport Refund", cancel["refund"])
		self.assertEqual(refund.status, "Pending")

		# A refused payout is recorded as failed and can be sent again with a new key.
		self.fake.payout_status = "FAILED"
		summary = payouts.send_refund(refund.name, "MTN Mobile Money", "+237670000006")
		self.assertEqual(summary["saspay_payout_status"], "Failed")
		first_key = self.fake.last("POST", "/payouts/initialize/")["headers"]["Idempotency-Key"]

		self.fake.payout_status = "PENDING"
		summary = payouts.send_refund(refund.name, "MTN Mobile Money", "+237670000006")
		self.assertEqual(summary["saspay_payout_status"], "Pending")
		call = self.fake.last("POST", "/payouts/initialize/")
		self.assertNotEqual(call["headers"]["Idempotency-Key"], first_key)
		self.assertEqual(call["json"]["method"], "mtn_cm")
		self.assertEqual(call["json"]["recipient"], {"msisdn": "670000006"})
		self.assertEqual(call["json"]["amount"], f"{flt(refund.refund_amount):.2f}")
		with self.assertRaises(frappe.ValidationError):
			payouts.send_refund(refund.name)  # already in progress

		self.fake.payout_status = "SUCCESS"
		self.assertEqual(self._webhook(summary["saspay_payout_id"])["refund"], refund.name)
		refund.reload()
		self.assertEqual(refund.status, "Paid")
		self.assertEqual(refund.saspay_payout_status, "Successful")
		self.assertEqual(refund.payout_reference, f"OUT-{summary['saspay_payout_id'][:8]}")
		pe = frappe.get_doc("Payment Entry", refund.payment_entry)
		self.assertEqual(pe.paid_from, self.saspay_account)

	def test_urls_use_the_site_address_only(self):
		from ednix_transport.payments.providers import site_origin

		self.assertEqual(site_origin("https://maly.example.cm/travel/"), "https://maly.example.cm")
		self.assertEqual(site_origin("https://maly.example.cm:8443/x/y"), "https://maly.example.cm:8443")
		self._configure(callback_base_url="https://booking.example.test/travel")
		try:
			s = frappe.get_single("Mobile Money Settings")
			self.assertEqual(s.callback_base_url, "https://booking.example.test")
			self.assertEqual(
				s.saspay_webhook_url,
				"https://booking.example.test/api/method/ednix_transport.api.payments.saspay_webhook",
			)
			booking = self._pending_booking(phone="+237670000007")
			gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000007")
			self.assertEqual(
				self.fake.last("POST", "/softpay/")["json"]["return_url"],
				f"https://booking.example.test/travel/manage?ref={booking.name}",
			)
		finally:
			self._configure()

	def test_signature_helper_matches_the_documented_scheme(self):
		body = b'{"event":"webhook.test","data":{}}'
		ts = "1700000000"
		expected = hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
		self.assertTrue(verify_webhook_signature("s3cret", body, expected, ts, now=1700000100))
		self.assertFalse(verify_webhook_signature("s3cret", body, expected, ts, now=1700000400))
		self.assertFalse(verify_webhook_signature("s3cret", body + b" ", expected, ts, now=1700000100))
		self.assertFalse(verify_webhook_signature("", body, expected, ts, now=1700000100))

	def test_live_charges_xaf_only(self):
		from ednix_transport.payments.providers.base import ProviderError
		from ednix_transport.payments.providers.saspay import LIVE_URL, SasPayProvider

		live = SasPayProvider(frappe._dict(saspay_environment="Live"), "MTN Mobile Money")
		self.assertEqual(live.base_url, LIVE_URL)
		self.assertEqual(live.charge_currency("XAF"), "XAF")
		with self.assertRaises(ProviderError):
			live.charge_currency("USD")

	def test_customer_messages_for_failed_payments(self):
		from ednix_transport.payments.customer_messages import customer_message, failure_kind

		for reason, kind in (
			("FAILED: Solde insuffisant", "insufficient_funds"),
			("LOW_BALANCE_OR_PAYEE_LIMIT_REACHED_OR_NOT_ALLOWED", "insufficient_funds"),
			("NOT_ENOUGH_FUNDS", "insufficient_funds"),
			("FAILED: Transaction non confirmée par le client.", "not_confirmed"),
			("APPROVAL_REJECTED", "not_confirmed"),
			("The request was never sent to the provider.", None),
		):
			self.assertEqual(failure_kind(reason), kind, reason)

		tx = frappe._dict(
			payment_method="Orange Money",
			amount=10000,
			currency="XAF",
			failure_reason="FAILED: Transaction non confirmée par le client.",
		)
		self.assertIn("was not confirmed", customer_message(tx))
		settings = frappe._dict(
			insufficient_balance_message="Solde trop bas pour {amount} via {method}.",
			not_confirmed_message="Rechargez votre compte {method} ({amount}) puis réessayez. {x}",
		)
		self.assertTrue(customer_message(tx, settings).startswith("Rechargez votre compte Orange Money ("))
		self.assertTrue(customer_message(tx, settings).endswith(") puis réessayez. {x}"))
		tx.failure_reason = "Solde insuffisant"
		self.assertTrue(customer_message(tx, settings).endswith("via Orange Money."))
		tx.failure_reason = "Something else"
		self.assertIsNone(customer_message(tx, settings))

	def test_paid_booking_is_confirmed_by_the_status_check_and_the_poller(self):
		from ednix_transport.api.payments import get_payment_status

		sched = self._create_schedule()
		for check in ("status", "poller"):
			booking = self._pending_booking(seats=("1A",) if check == "status" else ("1B",), sched=sched)
			result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "670000001")
			tx = self._tx(result)
			# The money is recorded, but the process stops before the booking is confirmed.
			self.fake.status = "SUCCESS"
			with patch.object(gateway, "_ensure_booking_confirmed"):
				gateway.refresh_status(tx.name)
			self.assertEqual(
				frappe.db.get_value("Transport Payment Transaction", tx.name, "payment_status"), "Successful"
			)
			self.assertEqual(
				frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
			)

			if check == "status":
				st = get_payment_status(booking.name, booking.customer_phone, tx.transaction_reference)[
					"data"
				]
				self.assertEqual(st["booking_status"], "Confirmed")
				self.assertTrue(st["tickets"])
			else:
				gateway.poll_open_transactions()
			tx.reload()
			booking.reload()
			self.assertEqual(booking.booking_status, "Confirmed")
			self.assertEqual(booking.payment_status, "Paid")
			self.assertTrue(tx.payment_entry)
			self.assertEqual(frappe.db.get_value("Payment Entry", tx.payment_entry, "docstatus"), 1)
			invoices = frappe.get_all(
				"Sales Invoice", filters={"custom_transport_booking": booking.name, "docstatus": 1}
			)
			self.assertTrue(invoices)
			self.fake.status = "PENDING"

	def test_trip_dates_for_the_search_form(self):
		from frappe.utils import add_days, getdate

		from ednix_transport.website.data import upcoming_trip_dates

		doc = self._create_schedule()
		dates = upcoming_trip_dates()
		from_city = frappe.db.get_value("Bus Terminal", doc.departure_terminal, "city")
		to_city = frappe.db.get_value("Bus Terminal", doc.destination_terminal, "city")
		day = str(getdate(doc.departure_datetime))
		route = dates["routes"][f"{from_city}|{to_city}"]
		# Days are listed in order, from today, at most a few per route.
		self.assertEqual(route, sorted(route))
		self.assertTrue(route and len(route) <= 6)
		self.assertTrue(all(d >= str(add_days(getdate(), 0)) for d in dates["any"]))
		# The new trip's day is listed unless enough earlier days already fill the list.
		if day <= route[-1]:
			self.assertIn(day, route)
		if day <= dates["any"][-1]:
			self.assertIn(day, dates["any"])
