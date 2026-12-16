import json
import re
import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
import requests
from frappe.utils import add_to_date, flt, now_datetime

from ednix_transport.booking.reservation_engine import expire_unpaid_bookings
from ednix_transport.payments import gateway
from ednix_transport.tests.utils import TransportTestCase

MTN_BASE = "https://mtn.example.test"
OM_BASE = "https://orange.example.test"


class FakeResponse:
	def __init__(self, status_code=200, payload=None):
		self.status_code = status_code
		self._payload = payload
		self.text = json.dumps(payload) if payload is not None else ""

	def json(self):
		if self._payload is None:
			raise ValueError("no body")
		return self._payload


class FakeProviders:
	"""In-memory MTN + Orange APIs; records every request."""

	def __init__(self):
		self.calls = []
		self.mtn_status = "PENDING"
		self.om_status = "PENDING"
		self.amount = None  # amount the provider reports; defaults to what was requested
		self.currency = None
		self.requested = {}
		self.mtn_raise_on_pay = None
		self.om_pay_status = "PENDING"

	def __call__(self, method, url, **kwargs):
		self.calls.append({"method": method, "url": url, **kwargs})
		path = urlparse(url).path

		if url.startswith(MTN_BASE):
			if path == "/collection/token/":
				return FakeResponse(
					200, {"access_token": "mtn-token", "token_type": "access_token", "expires_in": 3600}
				)
			if path == "/collection/v1_0/requesttopay" and method == "POST":
				if self.mtn_raise_on_pay:
					raise self.mtn_raise_on_pay
				ref = kwargs["headers"]["X-Reference-Id"]
				self.requested[ref] = kwargs["json"]
				return FakeResponse(202)
			m = re.fullmatch(r"/collection/v1_0/requesttopay/(.+)", path)
			if m and method == "GET":
				body = self.requested.get(m.group(1))
				if not body:
					return FakeResponse(404, {"code": "RESOURCE_NOT_FOUND"})
				return FakeResponse(
					200,
					{
						"amount": str(self.amount if self.amount is not None else body["amount"]),
						"currency": self.currency or body["currency"],
						"financialTransactionId": f"MTN{uuid.uuid4().hex[:10]}",
						"externalId": body["externalId"],
						"payer": body["payer"],
						"status": self.mtn_status,
					},
				)

		if url.startswith(OM_BASE):
			if path == "/token":
				return FakeResponse(
					200, {"access_token": "om-token", "token_type": "bearer", "expires_in": 3600}
				)
			if path == "/omcoreapis/1.0.2/mp/init":
				token = f"MP{uuid.uuid4().hex[:24].upper()}"
				self.requested[token] = None
				return FakeResponse(
					200, {"message": "Payment request successfully initiated", "data": {"payToken": token}}
				)
			if path == "/omcoreapis/1.0.2/mp/pay":
				body = kwargs["json"]
				self.requested[body["payToken"]] = body
				return FakeResponse(
					200,
					{
						"message": "Merchant payment successfully initiated",
						"data": {
							"status": self.om_pay_status,
							"payToken": body["payToken"],
							"inittxnmessage": "Confirm with PIN",
						},
					},
				)
			m = re.fullmatch(r"/omcoreapis/1.0.2/mp/paymentstatus/(.+)", path)
			if m:
				body = self.requested.get(m.group(1))
				if not body:  # left open by an earlier test
					return FakeResponse(200, {"data": {"status": "EXPIRED", "payToken": m.group(1)}})
				return FakeResponse(
					200,
					{
						"message": "Transaction retrieved successfully",
						"data": {
							"status": self.om_status,
							"amount": int(self.amount if self.amount is not None else body["amount"]),
							"payToken": m.group(1),
							"txnid": f"MP{uuid.uuid4().hex[:8]}",
							"pin": body["pin"],
							"confirmtxnstatus": "200" if self.om_status == "SUCCESSFULL" else None,
						},
					},
				)
		return FakeResponse(500, {"error": f"unexpected {method} {url}"})

	def last(self, method, path_fragment):
		return [c for c in self.calls if c["method"] == method and path_fragment in c["url"]][-1]


class TestMobileMoney(TransportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._configure_settings(mtn_environment="Production")

	@classmethod
	def _configure_settings(cls, **overrides):
		s = frappe.get_single("Mobile Money Settings")
		s.callback_base_url = "https://booking.example.test"
		s.payment_timeout_minutes = 10
		s.enable_mtn = 1
		s.mtn_environment = "Production"
		s.mtn_base_url = MTN_BASE
		s.mtn_target_environment = "mtncameroon"
		s.mtn_subscription_key = "sub-key"
		s.mtn_api_user = str(uuid.uuid4())
		s.mtn_api_key = "api-key"
		s.mtn_sandbox_currency = "EUR"
		s.mtn_send_callback_url = 1
		s.enable_orange = 1
		s.orange_base_url = OM_BASE
		s.orange_currency = cls.currency
		s.orange_username = "om-user"
		s.orange_password = "om-pass"
		s.orange_x_auth_token = "x-auth"
		s.orange_channel_msisdn = "699000000"
		s.orange_channel_pin = "1234"
		s.enable_saspay = 0  # these tests use the operators' direct APIs
		s.update(overrides)
		s.save(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		self.fake = FakeProviders()
		patcher = patch("requests.request", side_effect=self.fake)
		patcher.start()
		self.addCleanup(patcher.stop)
		frappe.cache.delete_keys("ednix_transport:")

	def _pending_booking(self, seats=("1A",), phone="+237670000001"):
		sched = self._create_schedule()
		_hold, booking = self._book(sched, seats=seats, phone=phone)
		return sched, booking

	def _tx(self, result):
		return frappe.get_doc(
			"Transport Payment Transaction", {"transaction_reference": result["transaction_reference"]}
		)

	def _callback_params(self, url):
		q = parse_qs(urlparse(url).query)
		return q["ref"][0], q["token"][0]

	# ------------------------------------------------------------------ MTN

	def test_mtn_callback_confirms_booking_and_posts_payment(self):
		_sched, booking = self._pending_booking(seats=("1A", "1B"))
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "670 00 00 01")
		self.assertEqual(result["payment_status"], "Pending")

		pay = self.fake.last("POST", "/requesttopay")
		headers = pay["headers"]
		self.assertEqual(headers["Authorization"], "Bearer mtn-token")
		self.assertEqual(headers["X-Target-Environment"], "mtncameroon")
		self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "sub-key")
		uuid.UUID(headers["X-Reference-Id"])
		self.assertEqual(pay["json"]["payer"], {"partyIdType": "MSISDN", "partyId": "237670000001"})
		self.assertEqual(pay["json"]["currency"], booking.currency)
		self.assertEqual(flt(pay["json"]["amount"]), flt(booking.grand_total))
		token_call = self.fake.last("POST", "/collection/token/")
		self.assertEqual(token_call["auth"][1], "api-key")

		tx = self._tx(result)
		self.assertEqual(tx.provider_reference, headers["X-Reference-Id"])
		ref, token = self._callback_params(headers["X-Callback-Url"])
		self.assertEqual(ref, tx.transaction_reference)
		self.assertNotIn(token, json.dumps(tx.as_dict(), default=str))

		self.fake.mtn_status = "SUCCESSFUL"
		gateway.handle_callback("MTN Mobile Money", ref, token)
		tx.reload()
		booking.reload()
		self.assertEqual(tx.payment_status, "Successful")
		self.assertTrue(tx.provider_transaction_id.startswith("MTN"))
		self.assertEqual(booking.booking_status, "Confirmed")
		self.assertEqual(booking.payment_status, "Paid")
		self.assertEqual(frappe.db.count("Transport Ticket", {"booking": booking.name}), 2)
		pe = frappe.get_doc("Payment Entry", tx.payment_entry)
		self.assertEqual(pe.paid_to, self.clearing_account)
		self.assertEqual(pe.mode_of_payment, "MTN Mobile Money")

		# A repeated callback changes nothing.
		gateway.handle_callback("MTN Mobile Money", ref, token)
		self.assertEqual(
			frappe.db.count("Payment Entry", {"custom_payment_transaction": tx.name, "docstatus": 1}), 1
		)

	def test_callback_with_wrong_token_is_rejected_without_provider_call(self):
		_sched, booking = self._pending_booking()
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		calls_before = len(self.fake.calls)
		for ref, token in ((result["transaction_reference"], "forged"), ("unknown", "x"), (None, None)):
			with self.assertRaises(frappe.PermissionError):
				gateway.handle_callback("MTN Mobile Money", ref, token)
		self.assertEqual(len(self.fake.calls), calls_before)
		self.assertEqual(self._tx(result).payment_status, "Pending")

	def test_mtn_failure_keeps_booking_open_for_retry(self):
		_sched, booking = self._pending_booking()
		first = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		self.fake.mtn_status = "FAILED"
		self.assertEqual(gateway.refresh_status(self._tx(first).name)["payment_status"], "Failed")
		booking.reload()
		self.assertEqual(booking.booking_status, "Pending Payment")

		second = gateway.initiate_payment(booking.name, "Orange Money", "+237690000002")
		self.assertNotEqual(second["transaction_reference"], first["transaction_reference"])
		self.assertEqual(second["payment_status"], "Pending")

	def test_mtn_sandbox_uses_sandbox_currency_and_no_callback_header(self):
		self._configure_settings(mtn_environment="Sandbox", mtn_target_environment="sandbox")
		try:
			_sched, booking = self._pending_booking()
			result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
			pay = self.fake.last("POST", "/requesttopay")
			self.assertEqual(pay["json"]["currency"], "EUR")
			self.assertNotIn("X-Callback-Url", pay["headers"])
			self.fake.mtn_status = "SUCCESSFUL"
			self.assertEqual(gateway.refresh_status(self._tx(result).name)["payment_status"], "Successful")
		finally:
			self._configure_settings(mtn_environment="Production")

	def test_timeout_after_sending_keeps_payment_recoverable(self):
		_sched, booking = self._pending_booking()
		self.fake.mtn_raise_on_pay = requests.Timeout()
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		tx = self._tx(result)
		self.assertEqual(tx.payment_status, "Pending")
		self.assertTrue(tx.provider_reference)

		# The request never reached MTN: the status lookup returns 404 -> Failed.
		frappe.db.set_value("Transport Payment Transaction", tx.name, "status_checked_at", None)
		gateway.poll_open_transactions()
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", tx.name, "payment_status"), "Failed"
		)

	def test_duplicate_initiation_returns_open_request(self):
		_sched, booking = self._pending_booking()
		key = frappe.generate_hash(length=12)
		a = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001", idempotency_key=key)
		b = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001", idempotency_key=key)
		c = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		self.assertEqual(a["transaction_reference"], b["transaction_reference"])
		self.assertEqual(a["transaction_reference"], c["transaction_reference"])
		self.assertEqual(len([x for x in self.fake.calls if x["url"].endswith("/requesttopay")]), 1)
		with self.assertRaises(gateway.PaymentNotAllowed):
			gateway.initiate_payment(booking.name, "Orange Money", "+237690000002")

	# --------------------------------------------------------------- Orange

	def test_orange_payment_confirmed_by_polling(self):
		_sched, booking = self._pending_booking(phone="+237690000003")
		result = gateway.initiate_payment(booking.name, "Orange Money", "237 690 000 003")
		init = self.fake.last("POST", "/mp/init")
		self.assertEqual(init["headers"]["X-AUTH-TOKEN"], "x-auth")
		self.assertEqual(init["headers"]["Authorization"], "Bearer om-token")
		pay = self.fake.last("POST", "/mp/pay")["json"]
		self.assertEqual(pay["subscriberMsisdn"], "690000003")
		self.assertEqual(pay["channelUserMsisdn"], "699000000")
		self.assertEqual(pay["pin"], "1234")
		self.assertEqual(pay["orderId"], result["transaction_reference"])
		self.assertIn("orange_callback", pay["notifUrl"])
		tx = self._tx(result)
		self.assertEqual(tx.provider_reference, pay["payToken"])

		gateway.poll_open_transactions()  # still PENDING at Orange
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", tx.name, "payment_status"), "Pending"
		)

		self.fake.om_status = "SUCCESSFULL"
		frappe.db.set_value("Transport Payment Transaction", tx.name, "status_checked_at", None)
		gateway.poll_open_transactions()
		tx.reload()
		self.assertEqual(tx.payment_status, "Successful")
		self.assertNotIn("1234", tx.verification_response or "")
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Confirmed"
		)

	def test_orange_immediate_refusal_marks_failed(self):
		_sched, booking = self._pending_booking(phone="+237690000004")
		self.fake.om_pay_status = "FAILED"
		with self.assertRaises(gateway.PaymentNotAllowed):
			gateway.initiate_payment(booking.name, "Orange Money", "+237690000004")
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", {"booking": booking.name}, "payment_status"),
			"Failed",
		)

	def test_orange_refuses_booking_in_other_currency(self):
		_sched, booking = self._pending_booking(phone="+237690000006")
		self._configure_settings(orange_currency="XAF")
		self.addCleanup(self._configure_settings)
		calls_before = len(self.fake.calls)
		with self.assertRaises(gateway.PaymentNotAllowed):
			gateway.initiate_payment(booking.name, "Orange Money", "+237690000006")
		self.assertEqual(len(self.fake.calls), calls_before, "no request may reach Orange")
		self.assertEqual(
			frappe.db.get_value("Transport Payment Transaction", {"booking": booking.name}, "payment_status"),
			"Failed",
		)

	# ------------------------------------------------------ money received, booking not confirmable

	def test_underpaid_success_is_flagged_for_review(self):
		_sched, booking = self._pending_booking()
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		self.fake.mtn_status = "SUCCESSFUL"
		self.fake.amount = flt(booking.grand_total) - 100
		gateway.refresh_status(self._tx(result).name)
		tx = self._tx(result)
		self.assertEqual(tx.payment_status, "Under Review")
		self.assertTrue(tx.needs_review)
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
		)

	def test_paid_but_seat_lost_is_flagged_for_review(self):
		sched, booking = self._pending_booking()
		result = gateway.initiate_payment(booking.name, "Orange Money", "+237690000005")
		# Simulate the seat having been sold to someone else meanwhile.
		frappe.db.set_value(
			"Schedule Seat Inventory",
			{"schedule": sched.name, "seat_number": "1A"},
			{"status": "Sold", "active_hold": None, "booking": "SOMEONE-ELSE"},
		)
		frappe.db.commit()
		self.fake.om_status = "SUCCESSFULL"
		gateway.refresh_status(self._tx(result).name)
		tx = self._tx(result)
		self.assertEqual(tx.payment_status, "Successful")
		self.assertTrue(tx.needs_review)
		self.assertIn("could not be confirmed", tx.failure_reason)
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
		)

	def test_open_payment_blocks_booking_expiry_and_extends_holds(self):
		_sched, booking = self._pending_booking()
		result = gateway.initiate_payment(booking.name, "MTN Mobile Money", "+237670000001")
		tx = self._tx(result)
		hold_expiry = frappe.db.get_value("Seat Hold", {"booking": booking.name}, "expires_at")
		self.assertGreater(hold_expiry, tx.expires_at)

		frappe.db.set_value(
			"Transport Booking", booking.name, "payment_deadline", add_to_date(now_datetime(), minutes=-1)
		)
		expire_unpaid_bookings()
		self.assertEqual(
			frappe.db.get_value("Transport Booking", booking.name, "booking_status"), "Pending Payment"
		)

	def test_disabled_provider_is_refused(self):
		self._configure_settings(enable_orange=0)
		try:
			_sched, booking = self._pending_booking()
			with self.assertRaises(frappe.ValidationError):
				gateway.initiate_payment(booking.name, "Orange Money", "+237690000006")
		finally:
			self._configure_settings(mtn_environment="Production")
