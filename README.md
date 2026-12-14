# Ednix Transport

Intercity bus booking, ticketing and transport management for **ERPNext v15 / Frappe v15**,
with SYSCOHADA-aligned accounting.

Release 1 covers Milestones 1 and 2: app packaging, core DocTypes, concurrency-safe seat
reservation, QR ticket issuance, ERPNext Sales Invoice / Payment Entry posting and a public
booking API.

## Installation

```bash
cd ~/frappe-bench
bench get-app ednix_transport <git-repo-url>
bench --site <site> install-app ednix_transport
bench --site <site> migrate
bench --site <site> execute ednix_transport.setup.validation.run_full_validation
```

Then create, for each company:

1. a **Transport Accounting Settings** record (one per ERPNext company), and
2. Transport Company → Bus Terminals → Transport Branch → Route → Travel Class / Bus Type →
   Bus Seat Configuration → Transport Bus → Transport Driver → Transport Schedule.

Creating a schedule generates its **Schedule Seat Inventory** (one row per sellable seat).

Everything is reachable from the **Ednix Transport** workspace in the desk sidebar
(`/app/ednix-transport`) and from the `/apps` screen. The workspace has quick-access
shortcuts (new booking, bookings pending payment, open trips, tickets, payments, available
buses) and cards for Bookings & Ticketing, Trips, Network, Fleet & Crew, Accounting and
Settings.

## Booking flow

```
search_trips → get_seat_map → hold_seats ──► create_booking ──► (payment verified) ──► confirm
                                  │                 │                                   │
                       Seat Hold (10 min)   Booking: Pending Payment            Seats Sold, Tickets,
                                            holds extended to deadline          Sales Invoice, Payment Entry
```

* `hold_seats` locks the inventory rows (`SELECT … FOR UPDATE`, seat-number order) and returns a
  random hold token; only its SHA-256 hash is stored.
* `create_booking` locks the holds so a double-submitted checkout cannot create two bookings,
  prices every seat server-side and extends the holds to the payment deadline.
* `reservation_engine.confirm_booking_and_post_accounting` (internal, called once the
  payment provider confirms) locks the booking and the seats, marks them Sold, issues QR
  tickets, submits the Sales Invoice(s) and the Payment Entry, all in one database
  transaction, and is idempotent for repeated provider callbacks.
* Scheduler: expired holds are released every 2 minutes, unpaid bookings past their deadline
  are expired (and their seats freed) every 5 minutes.

## Public API

All endpoints are under `/api/method/ednix_transport.api.public.<name>`, are guest-accessible
and rate-limited per IP.

| Endpoint | Method | Purpose |
|---|---|---|
| `search_trips` | GET | `origin_city`, `destination_city`, `departure_date` |
| `get_seat_map` | GET | `schedule` |
| `hold_seats` | POST | `schedule`, `seat_numbers` (JSON list) |
| `release_seats` | POST | `schedule`, `hold_token` |
| `create_booking` | POST | `schedule`, `hold_token`, `passengers` (JSON list), `customer_name`, `customer_phone`, `customer_email` |
| `track_booking` | GET/POST | `booking_reference`, `customer_phone` |

A seat conflict returns HTTP 409 (`SeatUnavailableError`).

## Accounting

| Setting | SYSCOHADA | ERPNext constraint |
|---|---|---|
| Receivable | 411 | Asset, account type Receivable |
| Deferred transport revenue | 4191 (or 477 *Produits constatés d'avance*) | Liability, not a party account |
| Transport revenue | 706 | Income |
| VAT collected | 443 | Liability |
| Mobile money clearing | 585 / 52x | Asset, Bank or Cash type |
| Bank / Cash | 521 / 571 | Asset, Bank / Cash type |

* **At Confirmed Sale**: ticket lines credit 706 when the booking is confirmed.
* **On Trip Completion**: ticket lines credit the deferred revenue liability; when the
  schedule is set to *Completed*, one Journal Entry moves that schedule's net ticket revenue
  to 706. Cancelling that Journal Entry lets it be re-run.
* **Per Booking** invoicing creates one invoice with a line per ticket; **Per Ticket**
  creates one invoice per passenger.
* Invoices carry the net fare and add tax on top (`included_in_print_rate = 0`), with rounded
  totals disabled, so the invoice equals what the booking charged. Tax templates used for
  fares may only contain *On Net Total* rows. A booking cannot mix seats with different tax
  templates.
* Payment status on the booking is recomputed from submitted Payment Entries, so cancelling a
  Payment Entry reverts it.

## Tests

```bash
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app ednix_transport
```

The tests need an ERPNext company with a chart of accounts. On a fresh test site, create one
with ERPNext's own test setup first:

```bash
bench --site <site> execute erpnext.setup.utils.before_tests
```

The tests create their own accounts, tax template and master data, prefixed `EDX`.

## Not in this release

Payment-provider integrations (MTN MoMo / Orange Money initiation and webhooks), booking
cancellation and refunds, discounts and service charges (the fields exist; service charge
must be 0), return trips, boarding/validation UI, ticket PDFs.

## License

MIT
