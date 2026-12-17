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
| `get_seat_map` | GET | `schedule`; with `return_of` (the outbound trip) the prices are return-leg prices and the 12-hour rule is checked |
| `hold_seats` | POST | `schedule`, `seat_numbers` (JSON list) |
| `release_seats` | POST | `schedule`, `hold_token` |
| `create_booking` | POST | `schedule`, `hold_token`, `passengers` (JSON list), `customer_name`, `customer_phone`, `customer_email`; for a round trip also `journey_type` = `Round Trip`, `return_mode` = `Dated` or `Open`, and for a dated return `return_schedule`, `return_hold_token` and a `return_seat_number` per passenger |
| `track_booking` | GET/POST | `booking_reference`, `customer_phone` |

A seat conflict returns HTTP 409 (`SeatUnavailableError`). A return that breaks the round-trip
rules (see below) also returns HTTP 409 (`ReturnNotAllowed`).

## Round trips

A round trip is one booking, paid once, with one ticket per passenger for each leg. There are two
trip types, **One way** and **Round trip**, and customers choose one before the dates: it is the
first control of the search form, and the results page repeats it above the departures, so the
type is settled before a departure time is picked. For a round trip the customer then chooses either:

* **a return date**: after the outbound seats they pick the return trip and seats. Both sets of
  seats are held together and sold when the booking is paid; or
* **an open return**: the return ticket is paid now and stays *Open* (no trip, no seat, no QR
  code) until the customer chooses the trip from **My booking** or at an agency. It is valid for
  **Open Return Validity** days after the outbound departure (default 90).

Rules, checked on the server for every channel:

* a return can only be booked, or moved to another trip, if that trip leaves at least
  **Return Booking Cutoff** hours later (default **12 hours**);
* once a booked return is less than 12 hours away it can no longer be changed;
* the return must go from the outbound destination city back to the origin city, and leave after
  the outbound trip arrives;
* an open return covers a seat of the same class with no seat surcharge beyond what was paid.

Settings in **Transport Settings → Round Trips**: Sell Round Trips, Allow Open Returns,
Return Discount % (taken off the return leg's net fare, before tax), Return Booking Cutoff
(Hours Before Departure) and Open Return Validity (Days).

Accounting: the return ticket is a line on the booking's invoice like any ticket. With revenue
*On Trip Completion*, each ticket's revenue is released when its own trip is completed; a daily
job marks open returns that were never used as **Expired** and releases their revenue.

Cancellations work per ticket: each ticket is refunded by the policy for its own departure (an open
return gets the policy's best rate while it is valid). After the outbound has left, *Cancel* offers
only the return. If the operator cancels the **outbound** trip, the whole round trip is refunded
100%; if it cancels the **return** trip, the return tickets go back to *Open* (valid for at least
7 more days) so the passengers can choose another trip or cancel for a refund.

Desk: **Book Return** on a confirmed round-trip booking assigns free seats on a return trip (the
same rules apply). Website endpoints under `/api/method/ednix_transport.api.website.<name>`:
`return_trips` (`outbound`, `date`), and, authorised by booking reference and phone,
`my_return_trips`, `my_return_seat_map` and `book_my_return` (`schedule`, `seat_numbers`,
`hold_token` from `hold_seats`).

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
* **Every ticket is a Sales Invoice.** Each ticket sold (a round trip's return ticket
  included) gets its own Sales Invoice: the ticket's *Sales Invoice* field points to it and
  the invoice's *Transport Ticket* field points back. One Payment Entry settles all the
  invoices of a booking, and cancelling a ticket credits its own invoice only.
* **No VAT on tickets by default.** Tickets are sold tax exclusive: no VAT is computed or added,
  the fare is the price, and ticket invoices have no tax rows. Tick **Charge VAT on Tickets** in
  Transport Accounting Settings only if tickets must carry VAT again; the fare's tax template, or
  the *Default Tax Template*, then applies as described below.
* With VAT on, invoices carry the net fare and add tax on top (`included_in_print_rate = 0`), with rounded
  totals disabled, so the invoice equals what the booking charged. Tax templates used for
  fares may only contain *On Net Total* rows. A booking cannot mix seats with different tax
  templates.
* Payment status on the booking is recomputed from submitted Payment Entries, so cancelling a
  Payment Entry reverts it.
* **Selling Price List** (Transport Accounting Settings): ERPNext requires a price list on
  every invoice and normally takes it from the customer, the customer group or Selling
  Settings. Ticket invoices take it from this setting instead, so they work on sites where
  ERPNext has no default. Fares still come from the schedules, so its item prices are not
  used; it must be an enabled selling price list in the company's currency. `migrate` fills
  it for existing companies with the Selling Settings default, *Standard Selling* or another
  selling price list in the company currency, or creates *Ednix Transport <currency>*.
  ERPNext pricing rules are ignored on ticket invoices.

## Mobile money (MTN MoMo and Orange Money)

The operators can be reached directly (this section) or through SasPay (next section).

Customers pay a Pending Payment booking from their phone. The app sends a payment request to
the operator, the customer approves it on the handset with their PIN, and the booking is
confirmed (invoice, payment entry, tickets) once the operator reports success.

### Configuration

Open **Mobile Money Settings** (Ednix Transport workspace, Settings card).

| Field | Notes |
|---|---|
| Callback Base URL (Public Site URL) | Public `https://` address of this site, e.g. `https://dancorp.io`: the address only, without `/travel` or any other path (a path is removed on save). |
| Payment Timeout (minutes) | How long a request stays open. The booking's seats are held until then plus 5 minutes. |
| MTN: Environment, Base URL, Target Environment | Sandbox: `https://sandbox.momodeveloper.mtn.com`, target `sandbox`. **Production values come from MTN** when your account goes live. |
| MTN: Subscription Key, API User, API Key | From the MTN MoMo partner portal (Collection product). |
| MTN: Sandbox Currency | The sandbox only accepts EUR; requests are sent in this currency in Sandbox mode. |
| MTN: Send Callback URL | Production only. The callback host must match the one registered with MTN. |
| Orange: Base URL, Charge Currency | Default `https://api-s1.orange.cm`, `XAF`. Bookings in another currency are refused. |
| Orange: Username / Password, X-AUTH-TOKEN, Channel MSISDN, Channel PIN | Merchant credentials from Orange Cameroon. |

Secrets are stored as Password fields. Phone numbers are accepted in any common format
(`6XXXXXXXX`, `237…`, `+237 …`) and must be Cameroonian mobile numbers.

### Callbacks and polling

Each request gets its own callback URL:

```
https://<site>/api/method/ednix_transport.api.payments.mtn_callback?ref=<transaction>&token=<secret>
https://<site>/api/method/ednix_transport.api.payments.orange_callback?ref=<transaction>&token=<secret>
```

A callback is never trusted on its own: it only triggers a status lookup against the
operator's API, and the token must match the hash stored on the transaction. A scheduler job
(every 2 minutes) also polls every open request, so payments are confirmed even when a
callback never arrives. The scheduler must be enabled (`bench --site <site> enable-scheduler`).

### Statuses and review

`Initiated` → `Pending` → `Successful` / `Failed` / `Expired`. A transaction is set to
**Under Review** with *Needs Review* ticked when the operator reports success but the amount or
currency is short, or when the money arrived but the booking could not be confirmed (e.g. seats
already gone). These need a person: refund the customer or confirm manually. List them with the
filter *Needs Review = 1* on Transport Payment Transaction.

Bookings with an open mobile-money request are not expired. From the desk, use **Request Mobile
Money** on a booking and **Check Status with Provider** on a transaction.

**Confirmed automatically.** As soon as a payment is verified as successful (webhook, callback,
the website's status check or the 2-minute poller, whichever comes first) the booking is
confirmed: seats sold, tickets issued, Sales Invoice(s) and Payment Entry submitted. The SasPay
webhook does this right away, without waiting for a background worker; the website's status
check and the poller also confirm any booking that was paid but not yet confirmed.

**What the customer is told when a payment fails.** The operator's raw reason stays on the
transaction (*Failure Reason*) for staff. The website shows a plain message instead:
*Insufficient balance* when the operator reports a low balance ("Solde insuffisant",
`LOW_BALANCE…`, `NOT_ENOUGH_FUNDS`…), or *Payment not completed* when it was declined, cancelled
or not confirmed on the phone (operators often report a low balance this way too). Both texts
can be changed in **Mobile Money Settings › Customer Messages for Failed Payments**, with
`{amount}` and `{method}` as placeholders; empty fields use the built-in French/English texts.

### Mobile money API

Under `/api/method/ednix_transport.api.payments.<name>`, guest-accessible and rate-limited:

| Endpoint | Method | Purpose |
|---|---|---|
| `initiate_mobile_money_payment` | POST | `booking_reference`, `customer_phone`, `payment_method` (`mtn`/`orange` or the full name), `payer_phone`, optional `idempotency_key` |
| `get_payment_status` | GET/POST | `booking_reference`, `customer_phone`, `transaction_reference`; returns tickets once confirmed |

### Before going live: confirm with the operators

* **MTN**: the production base URL and `X-Target-Environment` value for Cameroon (e.g.
  `mtncameroon`), and the callback host you register. Test the full flow in the sandbox first.
* **Orange**: Orange Cameroon publishes no public documentation for the merchant payment API.
  The endpoints used (`/token`, `/omcoreapis/1.0.2/mp/init`, `mp/pay`,
  `mp/paymentstatus/{payToken}`) and the field names follow the open-source
  [orangemoney-go](https://github.com/NdoleStudio/orangemoney-go) client. Check them against
  the documentation Orange gives you with your merchant account, and do a small real payment
  before opening sales.

## SasPay

[SasPay](https://saspay.me) collects MTN Mobile Money and Orange Money Cameroon through one
account and one API (docs: <https://docs.saspay.me>). It can replace the direct MTN and Orange
integrations above, or carry only one of the two methods.

### Setting it up

1. Create a SasPay account at `app.saspay.me` (a separate **sandbox** account for testing, no
   KYC). In **Developer**, create a secret API key with scope `PAYIN` (or `BOTH` to pay refunds).
2. In **Mobile Money Settings › SasPay**, tick **Enable SasPay** and fill in:

| Field | Notes |
|---|---|
| Environment | `Sandbox` calls `sandbox-api.saspay.me` (test numbers, no real money); `Live` calls `api.saspay.me`. The key prefix (`sk_test_` / `sk_live_`) does not decide this. |
| Secret API Key | `sk_test_…` or `sk_live_…`. Used from the server only, stored as a Password field. |
| Webhook URL | Read only: `https://<site>/api/method/ednix_transport.api.payments.saspay_webhook`. Copy it exactly: it is **not** under `/travel`. |
| Webhook Signing Secret | Create a webhook in the SasPay dashboard with the URL above, subscribed to `transaction.success`, `transaction.failed` and `transaction.cancelled`. SasPay shows the secret **once**: paste it here. |
| Default Customer Email | SasPay needs an email for every payer; used when the booking has none. Give your own payments address. |
| Send MTN Mobile Money / Orange Money through SasPay | Ticked methods go through SasPay. An unticked method uses its direct API if that is enabled. |
| Who Pays the SasPay Fee | *Account Default*, *Customer Pays Fees* (added to what the customer pays) or *Company Pays Fees* (taken from what you receive). SasPay applies it only if "allow the API to choose the fee mode" is on in your SasPay account. |
| Pay Refunds through SasPay | Adds **Send with SasPay** to pending refunds (see below). |

3. In **Transport Accounting Settings**, set **SasPay Clearing Account**: a Bank-type ledger for
   the SasPay wallet. Payments collected and refunds paid through SasPay post there (the Mobile
   Money Clearing Account is used if it is empty). Set the **Gateway Fee Account** if the company
   pays the fees.

On the website and in the desk the customer still picks *MTN Mobile Money* or *Orange Money*:
nothing changes for them except the payment step.

### How a payment works

* The app calls `POST /payments/softpay/` with the network (`mtn_cm` or `orange_cm`), the payer's
  number, the amount as a decimal string and an **Idempotency-Key** (the transaction's key).
* Either the customer gets a prompt on the phone (usually MTN), or SasPay returns a payment page
  (`checkout_url`, normal for Orange Money). The website then sends the customer to that page, with
  a button to open it again. After paying, SasPay sends them back to *My booking*, which finds the
  booking from this browser and shows the tickets once the payment is confirmed. From the desk,
  **Request Mobile Money** shows the link to give to the customer.
* When SasPay reports a failure, its reason (from `GET /transactions/{id}/`) is saved in the
  transaction's *Failure Reason* and shown to the customer.
* The webhook URL answers `200` to everything, so SasPay's check when you add the webhook passes
  (it runs before the signing secret is known here). Only a correctly signed `transaction.*` event
  does anything; anything else is answered `ignored`. A signed event with the wrong secret is
  recorded in the **Error Log** ("SasPay webhook signature does not match"): copy the secret again.
* The status is always read from `GET /payments/{id}/verify/`. A webhook only triggers that check:
  its `X-Webhook-Signature` (HMAC-SHA256 of `timestamp.body` with the signing secret) and
  `X-Webhook-Timestamp` (at most 5 minutes old) are checked first, and the body itself is never
  recorded. The 2-minute poller also checks open SasPay payments, so a lost webhook only delays
  the confirmation.
* If SasPay's answer is lost (timeout), the request is sent again with the **same**
  Idempotency-Key: SasPay returns the payment it already created instead of pushing a second prompt.
* With *Company Pays Fees*, the fee SasPay keeps is stored on the transaction (*Gateway Fee*) and
  a Journal Entry moves it from the SasPay clearing account to the Gateway Fee Account.
* Transactions show their **Gateway** (`Direct` or `SasPay`); a transaction keeps its gateway even if
  the settings change later.

Bookings are charged in XAF. In **Live**, a booking in another currency is refused; the sandbox
accepts other currencies (SasPay converts them), so a test company in EUR or USD can be tried.

### Testing in the sandbox

In the sandbox, the **last digit** of the phone number decides the result: `0` success, `1`
failure, `2` insufficient balance, `9` stays pending, any other digit success. Use a full number,
e.g. `670000010`. Sandbox payment pages are on `sandbox-checkout.saspay.me`. The sandbox has no
payouts.

### Refunds through SasPay

With **Pay Refunds through SasPay** ticked, a pending Transport Refund has **Send with SasPay**:
choose MTN or Orange and the number, and the refund is sent from the SasPay wallet
(`POST /payouts/initialize/`, with an Idempotency-Key saved before the call). The refund shows
*Payout Status* Pending; when SasPay confirms (webhook or poller), the refund is recorded as paid
with a Payment Entry from the SasPay clearing account. A failed payout can be sent again.
**SasPay only accepts payouts from a whitelisted server IP**: add this server's public IP in the
SasPay dashboard first, or the call is refused with `ip_not_whitelisted`.

## Tickets, boarding and trip manifests

* **Identity documents.** Every passenger must give one ID document (type and number) to book,
  on the website, through the API and in the desk. Drivers and hostesses have ID fields too.
  The number must follow the format of its document type. It is checked on the website as it is
  typed (with the expected format shown under the field) and again on the server. Spaces, dots
  and dashes are removed and letters put in upper case before the check:

  | Document | Built-in format | Example |
  | --- | --- | --- |
  | National ID (CNI) | 9 digits (card number), or the 17-digit unique identification number | 123456789 |
  | CNI Receipt (Récépissé) | 6 to 20 letters and digits (`/` allowed) | CE01/123456 |
  | Passport | 8 or 9 letters and digits | AA1234567 |
  | Residence Permit | 6 to 20 letters and digits (`/` allowed) | CS123456 |
  | Driver License | 5 to 20 letters and digits (`/` allowed) | CE/123456/18 |
  | Birth Certificate (under 18) | 3 to 30 letters and digits (`/` allowed) | 123/2015 |
  | Other | 3 to 60 characters | |

  **Check these formats against the DGSN's current rules before going live.** If a format is
  different, add a row in Transport Settings › ID Number Formats (a regular expression, an
  explanation and an example): it replaces the built-in format for that type at once.
* **Terms at checkout.** Before *Continue to payment*, the website shows the **Key booking
  policies** and a required box: "I have read and agree to the terms and conditions, and I confirm
  that the passenger details provided are correct". The server refuses website bookings without
  it, and the booking keeps the time it was ticked (*Terms Accepted At*). The full terms are at
  `/travel/terms` (linked from the box and the footer). The built-in policies and terms use the
  company name and the live settings (open return validity, refund policy). Replace them in
  Transport Settings › Terms and Booking Policies (one policy per line, `Title: text`), and have
  your own legal text reviewed. Untick *Require Acceptance of the Terms at Checkout* to turn the box off.
* **Printing tickets.** *Print or save as PDF* on the website, and the desk's Ednix Boarding Pass,
  print each ticket alone on one A4 landscape page.
* **Tickets** look like a boarding pass: price, seat and class on the coloured stub; the QR code,
  departure and arrival, the passenger's name, the trip type and the ticket's status on the right.
  The website shows them under My booking, and the desk prints them with the **Ednix Boarding
  Pass** print format (the default for Transport Ticket).
* **QR codes are links.** Scanning a ticket opens `/travel/verify?t=<ticket>&k=<secret>`. The page
  shows whether the ticket is valid, already used, cancelled, unpaid, open (return not booked) or
  fake, with the trip, the seat and the passenger. Only a hash of the secret is stored. Visitors
  see the ID number masked (`•••••3445`). Staff signed in to the desk (Booking Agent, Ticketing
  Officer, Transport Manager and above) see it in full and get a **Confirm boarding** button.
  The ticket then shows as already used to anyone who scans it again.
* **Ticket scanner** at `/travel/scan` (also **Scan Tickets** in the workspace, and in the website
  menu for staff). It works in any browser on a phone, tablet or computer: **Start the camera**
  reads the QR code live (the browser's own reader where there is one, otherwise the bundled jsQR
  decoder, so no internet service is used), or **Take or choose a photo** decodes a picture of the
  code. The ticket's verification page then opens, with **Confirm boarding** for signed-in staff
  and **Scan next ticket**. The live camera needs HTTPS (or localhost); over plain HTTP the photo
  button still works. Staff can also type a ticket number when a QR code is damaged; the page then
  asks them to check the passenger's ID document.
* **Bus number.** The ticket's stub shows the bus number and registration plate between the
  price and the seat, on the website and on the printed boarding pass.
  The links use the site's address: set `host_name` in the site config (for example
  `bench --site <site> set-config host_name https://booking.example.cm`) so they point at your
  public domain. Tickets issued before this release keep their old code; the app still accepts
  it, but scanning it with a phone camera shows text, not the page.
* **VIP trips and hostesses.** Tick **VIP Class** on a Travel Class (classes named "VIP" are
  ticked on update). Trips in that class show a **Hostess** field (from **Transport Hostess**,
  under Fleet & Crew), which must be filled in. Other trips have no hostess.
* **Trip manifest.** On a Transport Schedule, **Print Manifest** prints the crew (driver, assistant
  and, on VIP trips, the hostess) with their ID and licence, and every passenger on the trip by
  seat, with ID type and number, phone, ticket, leg and a boarded box. Return passengers booked
  onto the trip are included. Missing IDs are shown in red. The print format is
  **Ednix Trip Manifest**.
* **Dates** read dd-mm-yyyy on the website, whatever the browser's language. The update also sets
  the desk's date format (System Settings) to dd-mm-yyyy once; you can change it back there.

## Workspace

Everything is under the **Ednix Transport** module in the sidebar (and on the apps screen):
Bookings & Ticketing, Payments & Refunds (payment transactions, refunds, mobile money
settings), Trips, Network, Fleet & Crew, Accounting and Settings, plus shortcuts with live
counts (pending payments, open trips, payments under review, refunds due). The workspace is
re-synced from the app on every `bench migrate`, so new entries appear after an update.

## Cancellations and refunds

### Refund policy

Set in **Transport Settings → Cancellation & Refunds**. On install (or the first migrate after
upgrading) the policy is filled with defaults you should adjust:

| Cancelled at least … before departure | Refund |
|---|---|
| 48 hours | 90% |
| 24 hours | 75% |
| 2 hours | 50% |
| less than 2 hours | nothing |

The first rule whose hours are met applies. **Online Cancellation Cutoff** (default 2 hours)
stops customers cancelling themselves close to departure; agents can still cancel until
departure. Nothing can be cancelled once the trip has departed or a ticket has been
validated or boarded. A trip cancelled by the operator is always refunded 100%. On a round
trip each ticket is refunded by its own departure, so the quote's `refund_percent` is empty
when the tickets get different rates and every ticket row carries its own.

### What a cancellation does

* **Unpaid booking**: the seats are released. Nothing is posted.
* **Confirmed booking** (all tickets or only some):
  1. the seats go back on sale and the tickets are marked Cancelled (their QR codes stop working);
  2. a **credit note** (return Sales Invoice) is issued against the original invoice for the
     refunded share of each ticket, reversing that share of the revenue and of the VAT. The
     retained share stays invoiced as the cancellation fee;
  3. with revenue recognised *On Trip Completion*, the retained share is moved from the
     deferred revenue account to revenue at once by a Journal Entry;
  4. a **Transport Refund** records what was credited, what was kept, and how much money is
     owed back. If the booking was never paid (corporate credit), the credit note reduces the
     unpaid invoice and nothing is owed.

### Paying refunds back

Refunds are paid out by a person: send the money by MTN MoMo / Orange Money from the merchant
account, hand over cash, or make a bank transfer. Then open the Transport Refund and use
**Mark as Paid** with the payout reference. This posts a *Pay* Payment Entry from the matching
clearing, cash or bank account against the credit note, and sets the booking to *Refunded* or
*Partially Refunded*. Cancelling that Payment Entry puts the refund back to Pending. The
workspace shortcut **Refunds Due** counts refunds still to pay.

Automatic payouts are available through SasPay (see *Refunds through SasPay*). Payouts through
the operators' own APIs are not included: MTN needs a separate Disbursement subscription, and
Orange Cameroon's cash-in API is not publicly documented.

### Desk actions and API

* Booking: **Cancel Booking** (choose tickets, see the refund before confirming; managers may
  override the refund %).
* Trip (Transport Schedule): **Actions → Cancel Trip** closes it and cancels every booking with
  a full refund. Failures are listed and the action can be run again.
* Transport Refund: **Mark as Paid**.

Guest endpoints under `/api/method/ednix_transport.api.cancellations.<name>`, authorised by
booking reference and phone like `track_booking`:

| Endpoint | Method | Purpose |
|---|---|---|
| `get_cancellation_quote` | GET/POST | `booking_reference`, `customer_phone`, optional `tickets` (JSON list); returns the refund that would apply |
| `cancel_my_booking` | POST | same, plus `reason`; applies the policy |

## Customer website

A public booking site, built on the Frappe website module (`www/travel`). It reads and writes the
same DocTypes as the desk, so schedules, fares, seat holds, bookings, payments and cancellations
stay in sync without any import or export: a trip published in the desk is bookable at once, and a
seat sold at an agency disappears from the online seat map within seconds.

| Page | Route | What it does |
|---|---|---|
| Home | `/travel` | Search form, popular routes with live prices, payment options, refund policy, FAQ |
| Results | `/travel/search?from=…&to=…&date=…` | Departures for the day, a 14-day price strip, time/class filters, sorting |
| Booking | `/travel/book/<schedule>` | Seat map (refreshes every 15 s), passenger details, Mobile Money or cash, e-tickets |
| My booking | `/travel/my-booking` | Lookup by reference + phone: tickets with QR codes, pay a reservation, cancel |
| Agencies | `/travel/agencies` | Agencies with address, hours, open-now badge, call and map links |
| Help | `/travel/help` | Full FAQ, refund table, contact details |

The site works in French and English. It opens in the **Default Language** of Transport Settings,
and visitors switch language with the FR/EN buttons. The choice applies to everyone, including
people signed in to the desk or with a customer account (Frappe on its own would ignore it and use
their profile language), and to the messages returned by the website's API calls. The translations
are in `translations/fr.csv`; after changing that file without a migrate, run
`bench --site <site> clear-cache` so the new rows are picked up.

**Trips that are not available.** Customers never see Frappe's error screen under `/travel`:

- a trip that has departed, been cancelled, is full or closed for booking shows a **No available
  trip** page (HTTP 410) listing the next departures on the same route;
- an unknown address shows the site's own **Page not found** (404);
- any other failure is written to Error Log and shows a friendly error page (500).

If a trip closes while a customer is on its booking page, the page switches to the same
"no available trip" view.

**Look and feel.** Cards float above the page and lift on hover. Pages fade into each other where
the browser supports view transitions, sections reveal as they scroll into view, and each booking
step glides in. The header turns to frosted glass, and a back-to-top button appears on long pages.
On phones the booking summary floats as a rounded bar. Visitors who ask their device for reduced
motion get no animation.

### Settings

**Transport Settings → Customer Website**:

- **Website Enabled**: when unticked, all the pages return 404.
- **Use as Website Home Page**: points Website Settings → Home Page at `/travel`, or back again.
- **Title**, **Tagline** and **Announcement**: the announcement is a bar shown on every page.
- **Hero Image**.
- **Favicon**: the browser-tab icon. When empty, one is made from the Transport Company's logo:
  its symbol (the part left of the name) on a white rounded square, 192×192, saved once under
  `/files/edx-favicon-….png` and made again when the logo changes. The footer shows the same logo
  as the header.
- **Primary Colour** and **Accent Colour**.
- **Phone**, **WhatsApp** and **Email**: when empty, the Transport Company's values are used.
- **FAQ**: the questions you list replace the built-in answers. Rows can be limited to one language.

**Search form.** Each city field opens a drop-down list (on phones, a tap opens it without the
keyboard; on a computer you can also type to filter and use the arrow keys). Each list offers every
city except the one chosen in the other field, and shows the next departure on that route. When both
cities are chosen, the departure date jumps to the closest day with a trip that still has free
seats, and the quick-date buttons under it show the next three such days (on any route until a
route is chosen). "Today" and "Tomorrow" are used as labels when they are among them.

**Seat selection.** The bus is drawn from above: driver and doors at the front, windows down both
sides, the aisle in the middle. Seats are chairs with their number; taken seats show a person,
chosen seats turn orange with a tick. Filters (all, window, aisle, front seats) dim the other seats,
and hovering (or tapping) a seat shows its name, price and status. Seats of type *Special* get a
wheelchair badge (priority / reduced mobility), *VIP* and *Premium* a star. When a seat layout does
not mark window and aisle seats, the outer columns count as window seats and the seats next to the
aisle as aisle seats. The summary lists "Your selection (N seats)" with each seat's position and
price; on phones it is a bar at the bottom with the number of seats, the total and *Continue*.

Online payment options follow Mobile Money Settings (MTN / Orange enabled directly or through SasPay), shown with the MTN MoMo and Orange Money logos. The seat hold time,
payment deadline, maximum seats per booking and refund table come from the existing settings.

### How it connects to the app

- **Pages** run server-side through `get_context`. The browser then calls these guest endpoints:
  - `ednix_transport.api.website.search`
  - `ednix_transport.api.website.booking_details`
  - the existing seat, hold, booking, payment and cancellation endpoints in `api.public`,
    `api.payments` and `api.cancellations`
- **Customers** prove who they are with booking reference + phone. Any common Cameroon format is
  accepted (`677 12 34 56`, `+237…`, `00237…`). All guest endpoints are rate-limited.
- **Tickets** appear on the page as soon as the payment callback or poller confirms the booking.
  The page polls the payment status.
- **Cancellations** made on the site go through the same policy engine as desk cancellations:
  credit notes, a Transport Refund to pay out, and seats released for sale.

### Taking payment at an agency

A customer who chose "pay at an agency" shows the booking reference at the counter. The agent opens
the booking in the desk, clicks **Record Agency Payment**, and picks Agency Cash, Bank Card or Bank Transfer.
That issues the tickets, the invoice and the payment entry. Cash goes into the branch's cash account.
The customer sees the tickets on My booking straight away.

### Test guide

`docs/Ednix_Transport_Test_Guide.pdf` sets up a realistic test company and runs 14 test scripts with
expected results, including round trips with dated and open returns. It covers every settings screen with values: accounts, the TVA template, terminals,
agencies, seat maps, schedules, Mobile Money sandbox, website and WhatsApp.

### Deploying

```bash
cd ~/frappe-bench/apps/ednix_transport && git pull
```

```bash
bench --site <site> migrate
```

```bash
bench build --app ednix_transport
```

```bash
bench restart
```

Always finish with `bench restart` (on production, `sudo supervisorctl restart all` does the same).
`migrate` loads the new hooks into Redis, but web workers that were already running keep the
old Python code in memory until they restart.

The pages use their own stylesheet and script (`public/css/ednix_web.css` and
`public/js/ednix_web.js`), so nothing from the desk bundles is needed. The asset URLs change
whenever the files change, so browsers never keep a stale copy.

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

The tests create their own accounts, tax template and master data, prefixed `EDX`. Mobile money
and SasPay tests replace the HTTP APIs with fakes, so no network access or credentials are needed.

## Not in this release

Automatic refund payouts through the operators' own APIs (they are available through SasPay),
card and crypto payments through SasPay (SasPay charges those in USD only), discounts and service
charges (the fields exist; service charge must be 0). Changing the class of a return, or paying a
difference for a dearer return seat, is done by cancelling and rebooking.

## License

MIT

The ticket scanner bundles [jsQR](https://github.com/cozmo/jsQR) 1.4.0
(`ednix_transport/public/js/vendor/jsQR.js`), under the Apache License 2.0; see
`jsQR.LICENSE.txt` next to it.
