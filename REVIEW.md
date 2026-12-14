# Release 1 code review

This file records what was found in the Release 1 draft and what was changed. Everything
below was checked on a Frappe v15 / ERPNext v15 bench. The test suite (11 tests, two of them
real multi-connection race tests) passes, and the public API was exercised over HTTP as a
guest.

## Critical: correctness and money

| # | Finding | Fix |
|---|---|---|
| 1 | **Two customers could hold the same seat.** `create_seat_holds` read the schedule before taking the `FOR UPDATE` lock. That fixed its REPEATABLE READ snapshot, so the competing `Seat Hold` row was invisible. The seat was treated as a stale hold and taken over. Reproduced: 10 parallel requests, 10 holds on the same seat. | `lock_schedule()` commits, then locks the schedule row as the first statement. Seat operations on one schedule are serialised, and every later read sees current data. Regression test `test_concurrent_holds_on_same_seat_have_one_winner`, which fails (8 winners) without the fix. |
| 2 | **Duplicate provider callbacks were not safe.** Two concurrent `confirm_booking_and_post_accounting` calls both passed the "not Confirmed" check. The second then failed with "already sold to another booking", or, on a stale snapshot, could post a second invoice. | The booking is locked (after the schedule lock) and inventory records which booking bought each seat. Test `test_concurrent_duplicate_payment_callbacks_post_once`: 4 parallel callbacks give 1 invoice, 1 Payment Entry and 2 tickets. |
| 3 | **Tax-inclusive fares were invoiced wrongly.** The fare engine stored a net fare, but the invoice copied `included_in_print_rate` from the template. A tax-inclusive template extracted tax a second time. Also: ERPNext rounding (`rounded_total`) made invoice ≠ amount paid. All seats used `fares[0]`'s tax template. Non-"On Net Total" rows were silently ignored. | Invoices always post the net fare with tax added on top and `disable_rounded_total = 1`. The booking stores its tax template. Mixed tax templates in one booking are refused. Only "On Net Total" rows are accepted. The invoice total is checked against the booking before submit. Amounts are rounded to the currency precision (0 for XAF), not 2. Test `test_tax_inclusive_fare_reconciles_with_invoice`. |
| 4 | **"On Trip Completion" never recognised revenue.** Ticket revenue was credited to the liability account, and nothing ever moved it to 706. | `accounting/revenue_recognition.py`: completing a schedule posts one Journal Entry (deferred account → 706, per cost center) and links it on the tickets. Cancelling it allows a re-run. Test `test_per_ticket_invoices_and_trip_completion_revenue`. |
| 5 | **Any successful transaction could confirm any booking, for any amount.** There was no check that the transaction belonged to the booking, or that it covered the total. | The transaction must match the booking, company and currency, and must cover the total when payment is required. Test `test_underpayment_is_rejected`. |
| 6 | **Cancelling a Payment Entry left the booking "Paid".** | Paid/outstanding/status are recomputed from submitted Payment Entries on submit and on cancel. Test `test_payment_entry_cancel_reverts_booking_payment`. |
| 7 | **One hold token could create several bookings** (double-submitted checkout). | Holds are locked and refused once linked to a booking. Test `test_hold_token_cannot_create_two_bookings`. |
| 8 | **Seats were released while the customer was paying.** Holds expired after 10 min, but the payment window is 30 min. Expired bookings never freed their seats. | Holds are extended to the payment deadline when the booking is created. `expire_unpaid_bookings` (now every 5 min, was hourly) releases the holds. Test `test_unpaid_booking_expiry_frees_seats`. |
| 9 | **Customer creation failed on a standard ERPNext site.** Selling Settings' default group/territory is usually the root group, which ERPNext refuses on a Customer. | A non-group customer group and territory are picked. |
| 10 | **Guest could attach a booking to another customer by typing their email.** | Existing customers are matched by mobile number only. |

## Would not install or run

* `README.md` was referenced by `pyproject.toml` but missing, so the package could not build.
* No DocType folders had `__init__.py` or controller `.py` files, which Frappe requires for
  every DocType. 13 of the 22 DocTypes had no controller at all.
* DocType JSON lacked standard metadata (`modified`, `naming_rule`, …), and the JSON blocks
  contained `//` comments.
* `from frappe.utils.file_manager import save_file` is deprecated; QR codes are now saved as
  `File` documents.
* Field names `rows`, `columns`, `row_number`, `column_number` are SQL keywords or window
  functions in MariaDB. They were renamed to `grid_rows`, `grid_columns`, `seat_row` and
  `seat_column`. The API still returns `row_number` / `column_number`.
* `patches.txt` now uses the v15 `[pre_model_sync]` / `[post_model_sync]` format.

## Security

* Every guest endpoint is rate-limited per IP and restricted to GET or POST.
  `enable_guest_checkout` is now enforced.
* `max_seats_per_booking` (default 10) stops one guest holding a whole bus.
* The seat map no longer tells guests why a seat is unavailable.
* `release_seats` cannot release seats that already belong to a pending booking.
* `track_booking` returns 404 (not 417) for an unknown booking. Seat conflicts return 409.
* `run_full_validation` is restricted to System Manager / Transport Administrator.
* The guest session id was always `"Guest"`, so hashing it identified nothing. It is now only
  recorded for logged-in users.
* `verify_ticket_qr()` added (constant-time token check) for the boarding module.

## Data integrity and validation

* Schedule: route, branch, transport company, bus and crew must belong to the same company.
  Driver/assistant must be Active and licensed at departure. Bus insurance and inspection must
  be valid. Overlap checks cover the assistant too. A fare must exist for the default class,
  with one currency per schedule. The bus cannot be changed once inventory exists. Fare
  changes re-price only seats that are still Available.
* Seat configuration: seats must lie inside the grid; surcharges cannot be negative.
* Bus: the seat configuration must match the bus type and be active.
* Branch: cost center and cash account must belong to the company (cash account Cash-typed).
* Accounting settings: clearing accounts must be Bank/Cash ledgers. The deferred account may
  not be a party account. Cost center must be non-group. The ticket item must be non-stock.
  The tax template must belong to the company.
* Booking: `discount_amount` / `service_charge` are read-only. Service charge must be 0 until
  it is invoiced (it was added to the total but never billed).
* Cancelling a Sales Invoice unlinks it from the booking and tickets (comment added, instead of
  overwriting `remarks`).
* Indexes added on the hot paths (`Seat Hold(status, expires_at)`,
  `Schedule Seat Inventory(schedule, status)`, the invoice/payment custom fields, …).
* `search_trips` is a single joined query limited to future departures. It was N+1 queries
  over every schedule ever created, filtered in Python.

## Accounting note (no code change)

SYSCOHADA **4191** is *Clients – avances et acomptes reçus* (money received before an
invoice). Revenue that is already invoiced but relates to a future trip is conventionally
**477 – Produits constatés d'avance**. The "On Trip Completion" mode posts the invoice to the
configured deferred account, so map that field to 477 if your accountant prefers it. Any
non-party Liability account is accepted.

## Not covered by Release 1 (unchanged scope)

Discounts, service
charges, return trips, boarding/validation UI, ticket PDFs.

## Release 1.1: mobile money

MTN MoMo (Collection API) and Orange Money Cameroon (merchant payment API) were added, along
with `Mobile Money Settings`, provider fields on `Transport Payment Transaction`, a callback
and polling gateway, a public payment API, desk actions and 13 tests against faked operator
APIs. Design points:

* Callbacks only trigger a status lookup; the operator's API is the source of truth.
* The provider reference is saved before the payment request is sent, so a timeout leaves a
  transaction that can still be polled rather than an orphan.
* Amount and currency are checked before confirming; mismatches and paid-but-unconfirmable
  bookings go to *Under Review* instead of failing silently.
* One open request per booking; repeat requests with the same payer return it; idempotency
  keys are honoured.
* Open requests stop the booking from expiring, and its seat holds are extended to match.
* The Orange channel PIN is removed from stored provider responses.

## Release 1.2: cancellations and refunds

Cancellation of pending bookings and of some or all tickets of confirmed bookings, trip
cancellation by the operator, a configurable refund policy, credit notes, a `Transport Refund`
record and refund payout as a Payment Entry. 11 tests. Design points:

* Cancellation runs under the same schedule lock as booking, so it cannot race a payment
  confirmation or a seat sale; the whole cancellation is one database transaction.
* Credit notes are ERPNext returns against the original invoice. Returning a line uses up its
  quantity, so ERPNext itself refuses a second refund of the same ticket.
* The refund owed is read from the credit notes' outstanding balance, so a never-paid booking
  is credited without paying anything out.
* The retained share is recognised immediately in *On Trip Completion* mode; otherwise it would
  stay in the deferred revenue liability forever.
* Changes to existing code: booking paid/outstanding figures now net off refunds and credit
  notes; invoice idempotency and invoice-cancel handling ignore credit notes; repeated payment
  callbacks on a partly cancelled booking no longer try to re-sell its cancelled seats; QR
  verification rejects cancelled tickets.
