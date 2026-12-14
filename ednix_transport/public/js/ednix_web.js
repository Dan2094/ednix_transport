/* Ednix Transport booking website. Plain JavaScript, no build step.
 * Talks only to the app's whitelisted guest API, so what customers see is always
 * the live state of the back end (fares, seats, payments, tickets). */
(function () {
	"use strict";

	const C = window.EDX || {};
	const I18N = C.i18n || {};
	const BASE = C.base || "/travel";
	const LOCALE = C.lang === "fr" ? "fr-FR" : "en-GB";
	const API = {
		search: "ednix_transport.api.website.search",
		details: "ednix_transport.api.website.booking_details",
		seatMap: "ednix_transport.api.public.get_seat_map",
		hold: "ednix_transport.api.public.hold_seats",
		release: "ednix_transport.api.public.release_seats",
		book: "ednix_transport.api.public.create_booking",
		pay: "ednix_transport.api.payments.initiate_mobile_money_payment",
		payStatus: "ednix_transport.api.payments.get_payment_status",
		quote: "ednix_transport.api.cancellations.get_cancellation_quote",
		cancel: "ednix_transport.api.cancellations.cancel_my_booking",
	};

	// ------------------------------------------------------------------ helpers

	const t = (s, ...args) => String(I18N[s] || s).replace(/\{(\d+)\}/g, (_, i) => (args[i] ?? ""));
	const $ = (sel, root = document) => root.querySelector(sel);
	const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
	const esc = (v) =>
		String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
	const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
	const uid = () =>
		(window.crypto && crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`);

	// Dates from the server are wall-clock times in the operator's time zone. serverNow() gives "now"
	// on that same clock, so day defaults, countdowns and opening hours work whatever the browser's zone.
	const CLOCK_SKEW = C.now ? new Date(String(C.now).replace(" ", "T")) - Date.now() : 0;
	const serverNow = () => new Date(Date.now() + (Number.isFinite(CLOCK_SKEW) ? CLOCK_SKEW : 0));

	const fmt = {
		money(amount, currency) {
			if (amount === null || amount === undefined || amount === "") return "—";
			const n = new Intl.NumberFormat(LOCALE, { maximumFractionDigits: 0 }).format(Number(amount));
			const cur = currency || C.currency || "XAF";
			return `${n} ${cur === "XAF" ? "FCFA" : cur}`;
		},
		parse(dt) {
			if (!dt) return null;
			return dt instanceof Date ? dt : new Date(String(dt).replace(" ", "T"));
		},
		time(dt) {
			const d = fmt.parse(dt);
			return d ? d.toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" }) : "";
		},
		date(dt, opts) {
			const d = fmt.parse(dt);
			return d ? d.toLocaleDateString(LOCALE, opts || { weekday: "long", day: "numeric", month: "long" }) : "";
		},
		dateTime(dt) {
			return `${fmt.date(dt, { weekday: "short", day: "numeric", month: "short" })} · ${fmt.time(dt)}`;
		},
		duration(min) {
			min = Number(min) || 0;
			const h = Math.floor(min / 60);
			const m = min % 60;
			return h ? `${h} h${m ? ` ${String(m).padStart(2, "0")}` : ""}` : `${m} min`;
		},
		countdown(ms) {
			const s = Math.max(0, Math.floor(ms / 1000));
			return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
		},
	};

	/** Cameroon mobile numbers -> +2376XXXXXXXX, or null when not valid. */
	function normalizePhone(value) {
		let d = String(value || "").replace(/\D/g, "");
		if (d.startsWith("00")) d = d.slice(2);
		if (d.length === 9) d = "237" + d;
		return /^2376\d{8}$/.test(d) ? `+${d}` : null;
	}

	class ApiError extends Error {
		constructor(message, status) {
			super(message);
			this.status = status;
		}
	}

	function extractMessage(body, fallback) {
		try {
			if (body && body._server_messages) {
				const msgs = JSON.parse(body._server_messages).map((m) => {
					try {
						return JSON.parse(m).message;
					} catch (e) {
						return m;
					}
				});
				const text = msgs.filter(Boolean).join(" ");
				if (text) return text.replace(/<[^>]+>/g, "");
			}
			if (body && body.exception) return String(body.exception).split(":").slice(1).join(":").trim() || fallback;
		} catch (e) {
			/* fall through */
		}
		return fallback;
	}

	async function api(method, params = {}, { post = false } = {}) {
		const headers = { Accept: "application/json" };
		if (C.csrf) headers["X-Frappe-CSRF-Token"] = C.csrf;
		let url = `/api/method/${method}`;
		const init = { method: post ? "POST" : "GET", headers, credentials: "same-origin" };
		const clean = Object.fromEntries(
			Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "")
				.map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : String(v)])
		);
		if (post) {
			headers["Content-Type"] = "application/x-www-form-urlencoded";
			init.body = new URLSearchParams(clean).toString();
		} else if (Object.keys(clean).length) {
			url += `?${new URLSearchParams(clean)}`;
		}
		let res;
		try {
			res = await fetch(url, init);
		} catch (e) {
			throw new ApiError(t("Connection problem. Check your internet and try again."), 0);
		}
		let body = null;
		try {
			body = await res.json();
		} catch (e) {
			/* not JSON */
		}
		if (!res.ok) {
			const fallback =
				res.status === 429 ? t("Too many attempts. Please wait a minute.") : t("Something went wrong. Please try again.");
			throw new ApiError(extractMessage(body, fallback), res.status);
		}
		const msg = body && body.message;
		return msg && Object.prototype.hasOwnProperty.call(msg, "data") ? msg.data : msg;
	}

	function toast(message, type = "info", ms = 4500) {
		const region = $(".toast-region");
		if (!region) return;
		const el = document.createElement("div");
		el.className = `toast toast-${type}`;
		el.textContent = message;
		region.appendChild(el);
		setTimeout(() => el.remove(), ms);
	}

	function setLoading(btn, on) {
		if (!btn) return;
		btn.classList.toggle("loading", on);
		btn.disabled = on;
	}

	const store = {
		get(area, key, fallback = null) {
			try {
				const v = window[area].getItem(key);
				return v ? JSON.parse(v) : fallback;
			} catch (e) {
				return fallback;
			}
		},
		set(area, key, value) {
			try {
				if (value === null) window[area].removeItem(key);
				else window[area].setItem(key, JSON.stringify(value));
			} catch (e) {
				/* storage full or blocked */
			}
		},
	};

	function rememberBooking(ref, phone, trip) {
		const list = store.get("localStorage", "edx-recent", []).filter((b) => b.ref !== ref);
		list.unshift({ ref, phone, label: trip ? `${trip.from_city} → ${trip.to_city}` : "", date: trip ? trip.departure_datetime : "" });
		store.set("localStorage", "edx-recent", list.slice(0, 5));
	}

	const ICONS = {
		arrow: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>',
		check: '<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
		phone: '<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2" width="12" height="20" rx="2"/><path d="M10 18h4M9 9l2 2 4-4"/></svg>',
		clock: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
		seat: '<svg class="icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4h8a2 2 0 0 1 2 2v7H8a2 2 0 0 1-2-2z"/><path d="M5 13h13a2 2 0 0 1 2 2v2H5z"/></svg>',
		pin: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s7-7.2 7-12a7 7 0 1 0-14 0c0 4.8 7 12 7 12z"/><circle cx="12" cy="10" r="2.5"/></svg>',
	};

	// ------------------------------------------------------------------ common UI

	function initCommon() {
		const toggle = $(".nav-toggle");
		const nav = $("#site-nav");
		if (toggle && nav) {
			toggle.addEventListener("click", () => {
				const open = nav.classList.toggle("open");
				toggle.setAttribute("aria-expanded", String(open));
			});
		}
		$$(".lang-switch button").forEach((b) =>
			b.addEventListener("click", () => {
				document.cookie = `preferred_language=${b.dataset.lang}; path=/; max-age=31536000; SameSite=Lax`;
				const url = new URL(location.href);
				url.searchParams.delete("_lang");
				location.replace(url.toString());
			})
		);
		$$("[data-duration]").forEach((el) => (el.textContent = fmt.duration(el.dataset.duration)));
		$$("[data-date]").forEach((el) => (el.textContent = fmt.date(el.dataset.date)));
		$$("[data-toggle-target]").forEach((btn) => {
			const target = $(btn.dataset.toggleTarget);
			btn.addEventListener("click", () => {
				target.hidden = !target.hidden;
				btn.setAttribute("aria-expanded", String(!target.hidden));
				if (!target.hidden) {
					const first = $("input", target);
					if (first) first.focus();
				}
			});
		});
		$$("[data-search-form]").forEach(initSearchForm);
	}

	function isoDay(offset = 0) {
		const d = serverNow();
		d.setDate(d.getDate() + offset);
		return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
	}

	function initSearchForm(form) {
		const from = $("[name=from]", form);
		const to = $("[name=to]", form);
		const date = $("[name=date]", form);
		date.min = isoDay(0);
		if (!date.value || date.value < date.min) date.value = date.min;
		$("[data-swap]", form).addEventListener("click", () => {
			[from.value, to.value] = [to.value, from.value];
		});
		$$("[data-day]", form).forEach((b) =>
			b.addEventListener("click", () => {
				date.value = isoDay(Number(b.dataset.day));
			})
		);
		form.addEventListener("submit", (e) => {
			if (from.value.trim() && from.value.trim().toLowerCase() === to.value.trim().toLowerCase()) {
				e.preventDefault();
				toast(t("Departure and destination must be different."), "error");
				to.focus();
			}
		});
	}

	// ------------------------------------------------------------------ search results

	function periodOf(time) {
		const h = Number(String(time).slice(0, 2));
		if (h >= 5 && h < 12) return "morning";
		if (h >= 12 && h < 17) return "afternoon";
		if (h >= 17 && h < 21) return "evening";
		return "night";
	}

	function initSearch() {
		const state = Object.assign({ filters: { period: "", cls: "" }, sort: "departure" }, window.EDX_RESULTS || {});
		const params = new URLSearchParams(location.search);
		const results = $("[data-results]");
		const strip = $("[data-date-strip]");
		const classGroup = $('[data-filter="class"]');

		function renderStrip() {
			strip.innerHTML = (state.days || [])
				.map((d) => {
					const day = fmt.parse(`${d.date} 12:00:00`);
					return `<button type="button" role="tab" class="date-pill ${d.trips ? "" : "none"}" data-date="${d.date}" aria-selected="${d.date === state.date}">
						<span class="dow">${esc(day.toLocaleDateString(LOCALE, { weekday: "short" }))}</span>
						<span class="day">${esc(day.toLocaleDateString(LOCALE, { day: "numeric", month: "short" }))}</span>
						<span class="price">${d.price_from != null ? esc(fmt.money(d.price_from, state.trips[0] && state.trips[0].currency)) : esc(t("No trips"))}</span>
					</button>`;
				})
				.join("");
			const active = $('[aria-selected="true"]', strip);
			if (active) active.scrollIntoView({ block: "nearest", inline: "center" });
		}

		function renderClasses() {
			const classes = [...new Set((state.trips || []).flatMap((tr) => tr.classes.map((c) => c.travel_class)))];
			if (classes.length < 2) {
				classGroup.innerHTML = "";
				return;
			}
			classGroup.innerHTML =
				`<button type="button" class="chip ${state.filters.cls ? "" : "active"}" data-value="">${esc(t("All classes"))}</button>` +
				classes.map((c) => `<button type="button" class="chip ${state.filters.cls === c ? "active" : ""}" data-value="${esc(c)}">${esc(c)}</button>`).join("");
		}

		function tripCard(tr) {
			const full = !tr.seats_left;
			const seatsTag = full
				? `<span class="tag tag-danger">${esc(t("Full"))}</span>`
				: tr.seats_left <= 5
					? `<span class="tag tag-warn">${ICONS.seat} ${esc(t("Only {0} seats left", tr.seats_left))}</span>`
					: `<span class="tag tag-ok">${ICONS.seat} ${esc(t("{0} seats", tr.seats_left))}</span>`;
			const classTags = tr.classes.map((c) => `<span class="tag">${esc(c.travel_class)}</span>`).join("");
			const href = `${BASE}/book/${encodeURIComponent(tr.name)}?pax=${state.pax || 1}`;
			return `<article class="trip-card ${full ? "full" : ""}">
				<div class="trip-times">
					<div><strong>${esc(tr.departure_time)}</strong><small>${esc(tr.from_terminal)}</small></div>
					<div class="trip-line"><span>${esc(fmt.duration(tr.duration_minutes))}</span></div>
					<div><strong>${esc(tr.arrival_time)}${tr.arrives_next_day ? "<sup>+1</sup>" : ""}</strong><small>${esc(tr.to_terminal)}</small></div>
				</div>
				<div class="trip-tags">${seatsTag}${classTags}</div>
				<div class="trip-buy">
					<div class="trip-price"><small>${esc(t("from"))}</small>${esc(fmt.money(tr.price_from, tr.currency))}</div>
					${full ? `<button class="btn btn-ghost" disabled>${esc(t("Full"))}</button>` : `<a class="btn btn-primary" href="${href}">${esc(t("Select seats"))} ${ICONS.arrow}</a>`}
				</div>
			</article>`;
		}

		function renderResults() {
			let trips = (state.trips || []).slice();
			if (state.filters.period) trips = trips.filter((tr) => periodOf(tr.departure_time) === state.filters.period);
			if (state.filters.cls) trips = trips.filter((tr) => tr.classes.some((c) => c.travel_class === state.filters.cls));
			const key = { price: (x) => x.price_from ?? Infinity, duration: (x) => x.duration_minutes, departure: (x) => x.departure_datetime }[state.sort];
			trips.sort((a, b) => (key(a) > key(b) ? 1 : key(a) < key(b) ? -1 : 0));
			trips.sort((a, b) => (!a.seats_left) - (!b.seats_left));

			const line = $("[data-summary-line]");
			if (line) {
				const count = (state.trips || []).length;
				line.textContent = `${fmt.date(`${state.date} 12:00:00`)} · ${count === 1 ? t("1 departure") : t("{0} departures", count)} · ${state.pax > 1 ? t("{0} passengers", state.pax) : t("1 passenger")}`;
			}
			if (!trips.length) {
				const next = (state.days || []).find((d) => d.trips && d.date > state.date);
				results.innerHTML = `<div class="empty-state panel">
					<h2>${esc(state.trips && state.trips.length ? t("No trips match these filters") : t("No departures on this day"))}</h2>
					<p class="muted">${esc(next ? t("The next departure is on {0}.", fmt.date(`${next.date} 12:00:00`)) : t("Try another date or route."))}</p>
					${next ? `<button class="btn btn-primary" data-goto="${next.date}">${esc(t("Show {0}", fmt.date(`${next.date} 12:00:00`, { day: "numeric", month: "long" })))}</button>` : ""}
				</div>`;
				return;
			}
			results.innerHTML = trips.map(tripCard).join("");
		}

		async function load(date, { silent = false } = {}) {
			if (!silent) results.innerHTML = '<div class="skeleton skeleton-card"></div>'.repeat(3);
			try {
				const data = await api(API.search, { from_city: params.get("from"), to_city: params.get("to"), date });
				Object.assign(state, data);
				params.set("date", state.date);
				history.replaceState(null, "", `${location.pathname}?${params}`);
				const dateInput = $("#sf-date");
				if (dateInput) dateInput.value = state.date;
				renderStrip();
				renderClasses();
				renderResults();
			} catch (e) {
				if (!silent) results.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
			}
		}

		strip.addEventListener("click", (e) => {
			const pill = e.target.closest(".date-pill");
			if (pill && pill.dataset.date !== state.date) load(pill.dataset.date);
		});
		results.addEventListener("click", (e) => {
			const go = e.target.closest("[data-goto]");
			if (go) load(go.dataset.goto);
		});
		document.addEventListener("click", (e) => {
			const chip = e.target.closest("[data-filter] .chip");
			if (!chip) return;
			const group = chip.closest("[data-filter]");
			const key = group.dataset.filter === "class" ? "cls" : "period";
			state.filters[key] = chip.dataset.value;
			$$(".chip", group).forEach((c) => c.classList.toggle("active", c === chip));
			renderResults();
		});
		$("[data-sort]").addEventListener("change", (e) => {
			state.sort = e.target.value;
			renderResults();
		});

		renderStrip();
		renderClasses();
		renderResults();
		// Seats sell while the page is open: refresh quietly every minute.
		setInterval(() => document.visibilityState === "visible" && load(state.date, { silent: true }), 60000);
	}

	// ------------------------------------------------------------------ payment widget (booking + manage)

	function paymentWidget(root, booking, { onPaid, onDone }) {
		const options = (C.payment_options || []).slice();
		const deadline = fmt.parse(booking.payment_deadline);
		let polling = false;

		function render() {
			root.innerHTML = `
				<div class="ref-box">
					<div><small class="muted">${esc(t("Booking reference"))}</small><br><strong>${esc(booking.ref)}</strong></div>
					<button type="button" class="btn btn-ghost btn-sm" data-copy>${esc(t("Copy"))}</button>
				</div>
				${deadline ? `<div class="notice notice-warn">${ICONS.clock}<span>${esc(t("Pay {0} before {1}, otherwise your seats are released.", fmt.money(booking.amount, booking.currency), fmt.dateTime(deadline)))}</span></div>` : ""}
				<div class="pay-methods" role="radiogroup" aria-label="${esc(t("Payment method"))}">
					${options
						.map(
							(o, i) => `<label class="pay-method ${o.brand}">
								<input type="radio" name="pay-method" value="${o.value}" ${i === 0 ? "checked" : ""}>
								<strong><i class="dot"></i>${esc(o.label)}</strong>
								<small>${esc(t("Approve on your phone"))}</small>
							</label>`
						)
						.join("")}
					<label class="pay-method cash">
						<input type="radio" name="pay-method" value="cash" ${options.length ? "" : "checked"}>
						<strong><i class="dot"></i>${esc(t("Pay at an agency"))}</strong>
						<small>${esc(t("Cash, before the deadline"))}</small>
					</label>
				</div>
				<div data-pay-body></div>`;
			$("[data-copy]", root).addEventListener("click", () => {
				navigator.clipboard && navigator.clipboard.writeText(booking.ref);
				toast(t("Reference copied"), "success", 2000);
			});
			$$("[name=pay-method]", root).forEach((r) => r.addEventListener("change", renderBody));
			renderBody();
		}

		function renderBody() {
			const body = $("[data-pay-body]", root);
			const method = $("[name=pay-method]:checked", root).value;
			if (method === "cash") {
				body.innerHTML = `
					<p>${esc(t("Show your booking reference at any agency and pay {0}. Your tickets are issued as soon as you pay.", fmt.money(booking.amount, booking.currency)))}</p>
					<div class="panel-actions">
						<a class="btn btn-ghost" href="${BASE}/agencies">${ICONS.pin} ${esc(t("Find an agency"))}</a>
						<button type="button" class="btn btn-primary" data-finish>${esc(t("Done"))}</button>
					</div>`;
				$("[data-finish]", body).addEventListener("click", () => onDone && onDone());
				return;
			}
			const label = options.find((o) => o.value === method).label;
			body.innerHTML = `
				<form data-pay-form novalidate>
					<label class="form-field">
						<span>${esc(t("{0} number to charge", label))}</span>
						<input name="payer_phone" type="tel" inputmode="tel" required value="${esc(booking.phone)}">
					</label>
					<div class="panel-actions">
						<span></span>
						<button type="submit" class="btn btn-primary">${esc(t("Pay {0}", fmt.money(booking.amount, booking.currency)))}</button>
					</div>
				</form>`;
			$("[data-pay-form]", body).addEventListener("submit", async (e) => {
				e.preventDefault();
				const input = $("[name=payer_phone]", body);
				const payer = normalizePhone(input.value);
				if (!payer) {
					input.setAttribute("aria-invalid", "true");
					toast(t("Enter a valid Cameroon mobile number."), "error");
					return;
				}
				const btn = $("button[type=submit]", body);
				setLoading(btn, true);
				try {
					const tx = await api(
						API.pay,
						{ booking_reference: booking.ref, customer_phone: booking.phone, payment_method: method, payer_phone: payer, idempotency_key: uid() },
						{ post: true }
					);
					waitFor(tx, label);
				} catch (err) {
					setLoading(btn, false);
					toast(err.message, "error", 7000);
				}
			});
		}

		async function waitFor(tx, label) {
			root.innerHTML = `
				<div class="pay-wait">
					<div class="phone-anim">${ICONS.phone}</div>
					<h3>${esc(t("Approve the payment on your phone"))}</h3>
					<ol>
						<li>${esc(t("A {0} prompt was sent to your phone.", label || tx.payment_method))}</li>
						<li>${esc(t("Enter your PIN to approve {0}.", fmt.money(tx.amount, tx.currency)))}</li>
						<li>${esc(t("Keep this page open. Your tickets appear automatically."))}</li>
					</ol>
					<p class="small muted" data-pay-status>${esc(t("Waiting for confirmation…"))}</p>
				</div>`;
			polling = true;
			const started = Date.now();
			while (polling) {
				await sleep(4000);
				if (document.visibilityState !== "visible" && Date.now() - started < 600000) continue;
				let st;
				try {
					st = await api(API.payStatus, { booking_reference: booking.ref, customer_phone: booking.phone, transaction_reference: tx.transaction_reference });
				} catch (e) {
					if (e.status === 429) await sleep(10000);
					continue;
				}
				if (st.payment_status === "Successful" && st.booking_status === "Confirmed") {
					polling = false;
					onPaid && onPaid();
					return;
				}
				if (st.payment_status === "Successful" || st.payment_status === "Under Review") {
					polling = false;
					root.innerHTML = `<div class="notice notice-info">${esc(t("We received your payment. Our team is confirming your booking and will contact you shortly."))}</div>`;
					return;
				}
				if (["Failed", "Expired", "Reversed"].includes(st.payment_status)) {
					polling = false;
					render();
					const reason = st.message ? ` (${st.message})` : "";
					$("[data-pay-body]", root).insertAdjacentHTML(
						"afterbegin",
						`<div class="notice notice-error">${esc(t("The payment did not go through{0}. You can try again or choose another method.", reason))}</div>`
					);
					return;
				}
				if (Date.now() - started > 15 * 60000) {
					polling = false;
					root.innerHTML = `<div class="notice notice-warn">${esc(t("Still waiting for the operator. Check My booking in a few minutes."))}</div>`;
					return;
				}
			}
		}

		render();
		if (booking.open_payment) waitFor(booking.open_payment, booking.open_payment.payment_method);
		return { stop: () => (polling = false) };
	}

	// ------------------------------------------------------------------ tickets

	function ticketsHTML(d, { headline = true } = {}) {
		const trip = d.trip;
		const tickets = (d.tickets || [])
			.map((tk) => {
				const cancelled = tk.ticket_status === "Cancelled";
				return `<article class="ticket ${cancelled ? "cancelled" : ""}">
					<div class="ticket-top">
						<div class="route">${esc(trip.from_city)} ${ICONS.arrow} ${esc(trip.to_city)}</div>
						<small>${esc(fmt.dateTime(trip.departure_datetime))} · ${esc(trip.from_terminal)}</small>
					</div>
					<div class="ticket-body">
						<dl>
							<dt>${esc(t("Passenger"))}</dt><dd>${esc(tk.passenger_name)}</dd>
							<dt>${esc(t("Seat"))}</dt><dd>${esc(tk.seat_number)}</dd>
							<dt>${esc(t("Ticket"))}</dt><dd>${esc(tk.name)}</dd>
							${cancelled ? `<dt>${esc(t("Status"))}</dt><dd>${esc(t("Cancelled"))}</dd>` : ""}
						</dl>
						${tk.qr ? `<img class="ticket-qr" src="${tk.qr}" alt="${esc(t("QR code for ticket {0}", tk.name))}">` : ""}
					</div>
				</article>`;
			})
			.join("");
		return `
			${headline ? `<div class="success-head"><div class="success-check">${ICONS.check}</div><h2>${esc(t("You're booked!"))}</h2><p class="muted">${esc(t("Show the QR code when boarding. Arrive 30 minutes before departure."))}</p></div>` : ""}
			<div class="ticket-grid">${tickets}</div>
			${(d.tickets || []).every((tk) => tk.ticket_status === "Cancelled") ? "" : `<div class="ticket-actions">
				<button type="button" class="btn btn-ghost" data-print>${esc(t("Print or save as PDF"))}</button>
				<button type="button" class="btn btn-ghost" data-ics>${esc(t("Add to calendar"))}</button>
				<a class="btn btn-whatsapp" target="_blank" rel="noopener" href="https://wa.me/?text=${encodeURIComponent(t("My bus booking {0}: {1} → {2}, {3}. {4}", d.booking_reference, trip.from_city, trip.to_city, fmt.dateTime(trip.departure_datetime), `${location.origin}${BASE}/my-booking?ref=${d.booking_reference}`))}">${esc(t("Share on WhatsApp"))}</a>
			</div>`}`;
	}

	function bindTicketActions(root, d) {
		const print = $("[data-print]", root);
		if (print) print.addEventListener("click", () => window.print());
		const ics = $("[data-ics]", root);
		if (ics) ics.addEventListener("click", () => downloadIcs(d));
	}

	function downloadIcs(d) {
		const stamp = (dt) => {
			const x = fmt.parse(dt);
			const p = (n) => String(n).padStart(2, "0");
			return `${x.getFullYear()}${p(x.getMonth() + 1)}${p(x.getDate())}T${p(x.getHours())}${p(x.getMinutes())}00`;
		};
		const trip = d.trip;
		const lines = [
			"BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Ednix Transport//Booking//EN", "BEGIN:VEVENT",
			`UID:${d.booking_reference}@${location.hostname}`,
			`DTSTART:${stamp(trip.departure_datetime)}`,
			`DTEND:${stamp(trip.estimated_arrival_datetime)}`,
			`SUMMARY:${trip.from_city} → ${trip.to_city} (${d.booking_reference})`,
			`LOCATION:${trip.from_terminal}${trip.from_address ? ", " + trip.from_address.replace(/\n/g, " ") : ""}`,
			`DESCRIPTION:${location.origin}${BASE}/my-booking?ref=${d.booking_reference}`,
			"BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", "DESCRIPTION:Bus departure", "END:VALARM",
			"END:VEVENT", "END:VCALENDAR",
		];
		const blob = new Blob([lines.join("\r\n")], { type: "text/calendar" });
		const a = document.createElement("a");
		a.href = URL.createObjectURL(blob);
		a.download = `${d.booking_reference}.ics`;
		a.click();
		setTimeout(() => URL.revokeObjectURL(a.href), 1000);
	}

	// ------------------------------------------------------------------ booking flow

	function initBook() {
		const B = window.EDX_BOOKING || {};
		if (!B.trip) return;
		const trip = B.trip;
		const policy = B.policy || {};
		const key = `edx-book-${trip.name}`;
		const saved = store.get("sessionStorage", key, {});
		const state = {
			pax: B.pax || 1,
			seats: [],
			selected: new Map(), // seat_number -> price
			hold: saved.hold || null,
			holdUntil: saved.holdUntil || 0,
			booking: saved.booking || null,
			contact: saved.contact || {},
			step: "seats",
		};
		let refreshTimer = null;
		let holdTimer = null;

		const panels = $$("[data-panel]");
		const stepper = $$("[data-stepper] li");
		const summary = $("[data-summary]");
		const continueBtn = $("[data-seats-continue]");
		const save = () =>
			store.set("sessionStorage", key, { hold: state.hold, holdUntil: state.holdUntil, booking: state.booking, contact: state.contact });

		function go(step) {
			state.step = step;
			const order = ["seats", "passengers", "payment", "tickets"];
			panels.forEach((p) => (p.hidden = p.dataset.panel !== step));
			stepper.forEach((li) => {
				const i = order.indexOf(li.dataset.step);
				li.classList.toggle("active", li.dataset.step === step);
				li.classList.toggle("done", i < order.indexOf(step));
			});
			summary.classList.toggle("no-action", step !== "seats");
			continueBtn.hidden = step !== "seats";
			clearInterval(refreshTimer);
			if (step === "seats") refreshTimer = setInterval(() => document.visibilityState === "visible" && loadSeats(true), 15000);
			window.scrollTo({ top: 0, behavior: "smooth" });
		}

		function renderSummary() {
			const rows = $("[data-summary-rows]");
			const seats = [...state.selected.entries()];
			rows.innerHTML = seats.length
				? seats.map(([s, price]) => `<div><dt>${esc(t("Seat {0}", s))}</dt><dd>${esc(fmt.money(price, trip.currency))}</dd></div>`).join("")
				: `<div><dt>${esc(t("No seat selected yet"))}</dt><dd></dd></div>`;
			const total = state.booking ? state.booking.amount : seats.reduce((a, [, p]) => a + Number(p || 0), 0);
			$("[data-summary-total]").textContent = total ? fmt.money(total, trip.currency) : "—";
			continueBtn.disabled = !seats.length;
			continueBtn.textContent = seats.length ? t("Continue with {0} seat(s)", seats.length) : t("Select your seats");
			const hint = $("[data-seat-hint]");
			if (hint) {
				const left = Math.max(0, state.pax - seats.length);
				hint.textContent = left ? t("Select {0} more seat(s).", left) : t("{0} seat(s) selected.", seats.length);
			}
		}

		// ---- seats
		async function loadSeats(silent) {
			const mapEl = $("[data-seat-map]");
			let data;
			try {
				data = await api(API.seatMap, { schedule: trip.name });
			} catch (e) {
				if (!silent) mapEl.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
				return;
			}
			state.seats = data.seats;
			const mine = new Set(state.hold ? state.hold.seats.map((s) => s.seat_number) : []);
			// Seats someone else took since our last look.
			for (const seat of data.seats) {
				if (state.selected.has(seat.seat_number) && seat.status !== "Available" && !mine.has(seat.seat_number)) {
					state.selected.delete(seat.seat_number);
					toast(t("Seat {0} was just taken by another traveller.", seat.seat_number), "error");
				}
			}
			$(".bus-frame").classList.toggle("driver-right", data.driver_position === "Front-Right");
			mapEl.style.gridTemplateColumns = `repeat(${data.columns}, auto)`;
			const byPos = new Map(data.seats.map((s) => [`${s.row_number}-${s.column_number}`, s]));
			let html = "";
			for (let r = 1; r <= data.rows; r++) {
				for (let c = 1; c <= data.columns; c++) {
					const s = byPos.get(`${r}-${c}`);
					if (!s) {
						html += '<span class="seat-gap" aria-hidden="true"></span>';
						continue;
					}
					const free = s.status === "Available" || mine.has(s.seat_number);
					const sel = state.selected.has(s.seat_number);
					const premium = s.seat_type && s.seat_type !== "Standard";
					const label = `${t("Seat {0}", s.seat_number)}${s.is_window ? `, ${t("window")}` : ""}${s.is_aisle ? `, ${t("aisle")}` : ""}, ${fmt.money(s.price, trip.currency)}${free ? "" : `, ${t("taken")}`}`;
					html += `<button type="button" class="seat ${sel ? "selected" : ""} ${premium ? "premium" : ""}" data-seat="${esc(s.seat_number)}" data-price="${s.price}"
						aria-pressed="${sel}" aria-label="${esc(label)}" title="${esc(label)}" ${free ? "" : "disabled"}>${esc(s.seat_number)}</button>`;
				}
			}
			mapEl.innerHTML = html;
			renderSummary();
		}

		$("[data-seat-map]").addEventListener("click", (e) => {
			const btn = e.target.closest(".seat");
			if (!btn || btn.disabled) return;
			const s = btn.dataset.seat;
			if (state.selected.has(s)) {
				state.selected.delete(s);
			} else {
				if (state.pax === 1 && state.selected.size === 1) state.selected.clear();
				if (state.selected.size >= (policy.max_seats || 10)) {
					toast(t("You can book up to {0} seats at once.", policy.max_seats || 10), "error");
					return;
				}
				state.selected.set(s, Number(btn.dataset.price));
			}
			$$(".seat", $("[data-seat-map]")).forEach((b) => {
				const on = state.selected.has(b.dataset.seat);
				b.classList.toggle("selected", on);
				b.setAttribute("aria-pressed", String(on));
			});
			renderSummary();
		});

		async function releaseHold() {
			if (!state.hold) return;
			const hold = state.hold;
			state.hold = null;
			state.holdUntil = 0;
			save();
			try {
				await api(API.release, { schedule: trip.name, hold_token: hold.hold_token }, { post: true });
			} catch (e) {
				/* it expires on its own */
			}
		}

		continueBtn.addEventListener("click", async () => {
			const seats = [...state.selected.keys()];
			if (!seats.length) return;
			const sameAsHold = state.hold && state.holdUntil > Date.now() &&
				state.hold.seats.map((s) => s.seat_number).sort().join() === seats.slice().sort().join();
			if (!sameAsHold) {
				setLoading(continueBtn, true);
				await releaseHold();
				try {
					state.hold = await api(API.hold, { schedule: trip.name, seat_numbers: seats }, { post: true });
					state.holdUntil = Date.now() + (policy.hold_minutes || 10) * 60000;
					save();
				} catch (e) {
					setLoading(continueBtn, false);
					toast(e.status === 409 ? t("Sorry, one of these seats was just taken. Please choose again.") : e.message, "error", 6000);
					loadSeats(true);
					return;
				}
				setLoading(continueBtn, false);
			}
			renderPassengers();
			go("passengers");
		});

		// ---- passengers
		function startHoldTimer() {
			clearInterval(holdTimer);
			const el = $("[data-hold-timer]");
			const tick = () => {
				const left = state.holdUntil - Date.now();
				if (left <= 0) {
					clearInterval(holdTimer);
					state.hold = null;
					save();
					toast(t("Your seats were released because the time ran out. Please choose again."), "error", 7000);
					state.selected.clear();
					loadSeats(false);
					go("seats");
					return;
				}
				el.innerHTML = `${ICONS.clock} ${esc(t("Seats held for {0}", fmt.countdown(left)))}`;
				el.classList.toggle("urgent", left < 120000);
			};
			tick();
			holdTimer = setInterval(tick, 1000);
		}

		function renderPassengers() {
			const form = $('[data-panel="passengers"]');
			const seats = state.hold.seats.map((s) => s.seat_number);
			const prev = state.contact.passengers || {};
			$("[data-passenger-forms]", form).innerHTML = seats
				.map(
					(s, i) => `<fieldset class="pax-box" data-pax="${esc(s)}">
						<legend>${esc(t("Passenger {0}", i + 1))}<span class="seat-tag">${esc(s)}</span></legend>
						<div class="form-grid">
							<label class="form-field"><span>${esc(t("Full name"))} *</span>
								<input name="full_name" required maxlength="140" autocomplete="${i === 0 ? "name" : "off"}" value="${esc((prev[s] || {}).full_name || "")}"></label>
							<label class="form-field"><span>${esc(t("Phone (optional)"))}</span>
								<input name="telephone" type="tel" inputmode="tel" value="${esc((prev[s] || {}).telephone || "")}"></label>
						</div>
						${i === 0 ? `<label class="checkbox"><input type="checkbox" data-same-as-contact> ${esc(t("I am this passenger"))}</label>` : ""}
						<details class="small"><summary>${esc(t("Add an ID document (optional)"))}</summary>
							<div class="form-grid">
								<label class="form-field"><span>${esc(t("ID type"))}</span>
									<select name="identification_type">
										<option value=""></option>
										<option value="National ID (CNI)">${esc(t("National ID (CNI)"))}</option>
										<option value="Passport">${esc(t("Passport"))}</option>
										<option value="Driver License">${esc(t("Driver License"))}</option>
										<option value="Other">${esc(t("Other"))}</option>
									</select></label>
								<label class="form-field"><span>${esc(t("ID number"))}</span><input name="identification_number" maxlength="60"></label>
							</div>
						</details>
					</fieldset>`
				)
				.join("");
			for (const [k, v] of Object.entries(state.contact)) {
				const input = form.elements[k];
				if (input && typeof v === "string") input.value = v;
			}
			const same = $("[data-same-as-contact]", form);
			if (same) {
				same.addEventListener("change", () => {
					const first = $('[data-pax] [name="full_name"]', form);
					if (same.checked) first.value = form.elements.customer_name.value;
				});
				form.elements.customer_name.addEventListener("input", () => {
					if (same.checked) $('[data-pax] [name="full_name"]', form).value = form.elements.customer_name.value;
				});
			}
			startHoldTimer();
		}

		function invalid(input, message) {
			input.setAttribute("aria-invalid", "true");
			input.focus();
			toast(message, "error");
			return false;
		}

		$('[data-panel="passengers"]').addEventListener("submit", async (e) => {
			e.preventDefault();
			const form = e.currentTarget;
			$$("[aria-invalid]", form).forEach((i) => i.removeAttribute("aria-invalid"));
			const name = form.elements.customer_name;
			const phone = form.elements.customer_phone;
			const email = form.elements.customer_email;
			if (!name.value.trim()) return invalid(name, t("Enter your full name."));
			const normalized = normalizePhone(phone.value);
			if (!normalized) return invalid(phone, t("Enter a valid Cameroon mobile number."));
			if (email.value && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value)) return invalid(email, t("Enter a valid email address."));
			const passengers = [];
			const remembered = {};
			for (const box of $$("[data-pax]", form)) {
				const full = $('[name="full_name"]', box);
				if (!full.value.trim()) return invalid(full, t("Enter the name of every passenger."));
				const tel = $('[name="telephone"]', box);
				if (tel.value && !normalizePhone(tel.value)) return invalid(tel, t("Enter a valid Cameroon mobile number."));
				const pax = {
					seat_number: box.dataset.pax,
					full_name: full.value.trim(),
					telephone: tel.value ? normalizePhone(tel.value) : normalized,
					identification_type: $('[name="identification_type"]', box).value,
					identification_number: $('[name="identification_number"]', box).value.trim(),
				};
				passengers.push(pax);
				remembered[box.dataset.pax] = { full_name: pax.full_name, telephone: tel.value };
			}
			state.contact = { customer_name: name.value.trim(), customer_phone: phone.value, customer_email: email.value.trim(), passengers: remembered };
			save();
			const btn = $("button[type=submit]", form);
			setLoading(btn, true);
			try {
				const bk = await api(
					API.book,
					{
						schedule: trip.name,
						hold_token: state.hold.hold_token,
						passengers,
						customer_name: state.contact.customer_name,
						customer_phone: normalized,
						customer_email: state.contact.customer_email,
					},
					{ post: true }
				);
				clearInterval(holdTimer);
				state.booking = { ref: bk.booking_reference, phone: normalized, amount: bk.grand_total, currency: bk.currency, payment_deadline: bk.payment_deadline };
				state.hold = null;
				save();
				rememberBooking(bk.booking_reference, normalized, trip);
				showPayment();
			} catch (err) {
				toast(err.message, "error", 7000);
				if (err.status === 409) {
					state.hold = null;
					save();
					loadSeats(false);
					go("seats");
				}
			} finally {
				setLoading(btn, false);
			}
		});

		$("[data-change-seats]").addEventListener("click", async () => {
			clearInterval(holdTimer);
			await releaseHold();
			await loadSeats(false);
			go("seats");
		});

		// ---- payment & tickets
		function showPayment() {
			renderSummary();
			$("[data-payment-intro]").textContent = t("Your seats are reserved. Pay now to receive your e-tickets.");
			paymentWidget($("[data-payment-widget]"), state.booking, {
				onPaid: showTickets,
				onDone: () => {
					store.set("sessionStorage", key, null);
					location.href = `${BASE}/my-booking?ref=${encodeURIComponent(state.booking.ref)}&phone=${encodeURIComponent(state.booking.phone)}`;
				},
			});
			go("payment");
		}

		async function showTickets() {
			go("tickets");
			const view = $("[data-ticket-view]");
			view.innerHTML = '<div class="skeleton skeleton-map"></div>';
			try {
				const d = await api(API.details, { booking_reference: state.booking.ref, customer_phone: state.booking.phone });
				view.innerHTML = ticketsHTML(d) + `<p class="center"><a href="${BASE}/my-booking?ref=${encodeURIComponent(d.booking_reference)}&phone=${encodeURIComponent(state.booking.phone)}">${esc(t("Manage this booking"))}</a></p>`;
				bindTicketActions(view, d);
				store.set("sessionStorage", key, null);
			} catch (e) {
				view.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
			}
		}

		// ---- resume where the customer left off (page refresh)
		(async () => {
			if (state.booking) {
				try {
					const d = await api(API.details, { booking_reference: state.booking.ref, customer_phone: state.booking.phone });
					if (["Confirmed", "Partially Cancelled"].includes(d.booking_status)) return showTickets();
					if (d.can_pay) {
						state.booking.amount = d.outstanding_amount;
						state.booking.open_payment = d.open_payment;
						return showPayment();
					}
				} catch (e) {
					/* start again below */
				}
				state.booking = null;
				save();
			}
			if (state.hold && state.holdUntil > Date.now()) {
				state.hold.seats.forEach((s) => state.selected.set(s.seat_number, null));
				await loadSeats(false);
				for (const s of state.seats) if (state.selected.has(s.seat_number)) state.selected.set(s.seat_number, s.price);
				renderSummary();
				renderPassengers();
				return go("passengers");
			}
			state.hold = null;
			save();
			await loadSeats(false);
			go("seats");
		})();
	}

	// ------------------------------------------------------------------ my booking

	const STATUS = {
		"Pending Payment": ["status-wait", "Awaiting payment"],
		Confirmed: ["status-ok", "Confirmed"],
		"Partially Cancelled": ["status-wait", "Partly cancelled"],
		Cancelled: ["status-bad", "Cancelled"],
		Expired: ["status-bad", "Expired"],
		Completed: ["status-neutral", "Completed"],
	};

	function initManage() {
		const form = $("[data-lookup-form]");
		const view = $("[data-booking-view]");
		const prefill = window.EDX_PREFILL || {};
		let current = null;
		let widget = null;

		function renderRecent() {
			const recent = store.get("localStorage", "edx-recent", []);
			$("[data-recent]").innerHTML = recent.length
				? `<span class="muted">${esc(t("Recent:"))}</span>` +
					recent.map((r, i) => `<button type="button" class="chip" data-recent-i="${i}">${esc(r.ref)}${r.label ? ` · ${esc(r.label)}` : ""}</button>`).join("")
				: "";
		}

		async function lookup(ref, phone) {
			ref = String(ref || "").trim().toUpperCase();
			const btn = $("button[type=submit]", form);
			setLoading(btn, true);
			if (widget) widget.stop();
			try {
				const d = await api(API.details, { booking_reference: ref, customer_phone: phone }, { post: true });
				current = { ref, phone, d };
				rememberBooking(ref, phone, d.trip);
				renderRecent();
				render();
				const url = new URL(location.href);
				url.search = "";
				history.replaceState(null, "", url);
			} catch (e) {
				view.innerHTML = `<div class="notice notice-error">${esc(e.status === 404 ? t("We could not find a booking with this reference and phone number.") : e.message)}</div>`;
			} finally {
				setLoading(btn, false);
			}
		}

		function render() {
			const { d } = current;
			const [cls, label] = STATUS[d.booking_status] || ["status-neutral", d.booking_status];
			const trip = d.trip;
			const refunds = (d.refunds || [])
				.map(
					(r) => `<li>${esc(fmt.money(r.refund_amount, d.currency))} — ${r.status === "Paid" ? esc(t("refunded")) : r.status === "Pending" ? esc(t("being processed")) : esc(t("no refund due"))}</li>`
				)
				.join("");
			view.innerHTML = `
				<div class="panel">
					<div class="booking-head">
						<div><small class="muted">${esc(t("Booking"))}</small><h2 style="margin:0">${esc(d.booking_reference)}</h2></div>
						<span class="status-badge ${cls}">${esc(t(label))}</span>
					</div>
					<div class="trip-strip">
						<div><strong>${esc(fmt.time(trip.departure_datetime))}</strong>${esc(trip.from_city)}<br><small>${esc(trip.from_terminal)}</small></div>
						<div class="trip-line"><span>${esc(fmt.date(trip.departure_datetime))}</span></div>
						<div><strong>${esc(fmt.time(trip.estimated_arrival_datetime))}</strong>${esc(trip.to_city)}<br><small>${esc(trip.to_terminal)}</small></div>
					</div>
					<dl class="kv">
						<div><dt>${esc(t("Total"))}</dt><dd>${esc(fmt.money(d.grand_total, d.currency))}</dd></div>
						<div><dt>${esc(t("Paid"))}</dt><dd>${esc(fmt.money(d.paid_amount, d.currency))}</dd></div>
						${Number(d.outstanding_amount) > 0 ? `<div><dt>${esc(t("To pay"))}</dt><dd>${esc(fmt.money(d.outstanding_amount, d.currency))}</dd></div>` : ""}
						${Number(d.refunded_amount) > 0 ? `<div><dt>${esc(t("Refunded"))}</dt><dd>${esc(fmt.money(d.refunded_amount, d.currency))}</dd></div>` : ""}
					</dl>
					${refunds ? `<div class="notice notice-info"><div>${esc(t("Refunds"))}<ul>${refunds}</ul></div></div>` : ""}
				</div>
				${d.can_pay ? `<div class="panel"><h2>${esc(t("Complete your payment"))}</h2><div data-pay></div></div>` : ""}
				${d.tickets && d.tickets.length && d.booking_status !== "Pending Payment" ? `<div class="panel" data-tickets>${ticketsHTML(d, { headline: false })}</div>` : ""}
				${d.booking_status === "Cancelled" ? "" : `<div class="panel" data-no-print>
					<h2>${esc(t("Cancel"))}</h2>
					${d.cancellation.quote ? `<p class="muted">${esc(d.booking_status === "Pending Payment" ? t("Release your reserved seats. Nothing has been paid.") : t("Cancel now and get {0}% back on cancelled tickets.", d.cancellation.quote.refund_percent))}</p><button type="button" class="btn btn-ghost" data-cancel>${esc(t("Cancel tickets"))}</button>` : `<p class="muted">${esc(d.cancellation.not_allowed_reason || t("This booking can no longer be cancelled online."))}</p>`}
				</div>`}`;
			if (d.can_pay) {
				widget = paymentWidget($("[data-pay]", view), {
					ref: d.booking_reference, phone: current.phone, amount: d.outstanding_amount, currency: d.currency,
					payment_deadline: d.payment_deadline, open_payment: d.open_payment,
				}, { onPaid: () => lookup(current.ref, current.phone), onDone: () => toast(t("See you at the agency!"), "success") });
			}
			const tk = $("[data-tickets]", view);
			if (tk) bindTicketActions(tk, d);
			const cancel = $("[data-cancel]", view);
			if (cancel) cancel.addEventListener("click", openCancel);
		}

		function openCancel() {
			const { d } = current;
			const active = (d.tickets || []).filter((x) => x.ticket_status !== "Cancelled");
			const pending = d.booking_status === "Pending Payment";
			const back = document.createElement("div");
			back.className = "modal-backdrop";
			back.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="cancel-title">
				<h2 id="cancel-title">${esc(t("Cancel your trip"))}</h2>
				${!pending && active.length > 1 ? `<p>${esc(t("Choose the tickets to cancel:"))}</p><div class="check-list">${active.map((x) => `<label><input type="checkbox" value="${esc(x.name)}" checked> ${esc(x.passenger_name)} · ${esc(t("Seat {0}", x.seat_number))}</label>`).join("")}</div>` : ""}
				<div data-quote class="notice notice-info">${esc(pending ? t("Your reserved seats will be released.") : t("Calculating your refund…"))}</div>
				<label class="form-field"><span>${esc(t("Reason (optional)"))}</span><textarea rows="2" maxlength="300" data-reason></textarea></label>
				<div class="modal-actions">
					<button type="button" class="btn btn-ghost" data-close>${esc(t("Keep my booking"))}</button>
					<button type="button" class="btn btn-danger" data-confirm>${esc(t("Confirm cancellation"))}</button>
				</div>
			</div>`;
			document.body.appendChild(back);
			const close = () => back.remove();
			$("[data-close]", back).addEventListener("click", close);
			back.addEventListener("click", (e) => e.target === back && close());
			document.addEventListener("keydown", function onKey(e) {
				if (e.key === "Escape") {
					close();
					document.removeEventListener("keydown", onKey);
				}
			});
			const chosen = () => $$(".check-list input:checked", back).map((i) => i.value);
			async function quote() {
				if (pending) return;
				const box = $("[data-quote]", back);
				const tickets = active.length > 1 ? chosen() : null;
				if (tickets && !tickets.length) {
					box.textContent = t("Select at least one ticket.");
					return;
				}
				try {
					const q = await api(API.quote, { booking_reference: current.ref, customer_phone: current.phone, tickets: tickets || undefined });
					box.textContent = t("Refund: {0} ({1}%). Kept as cancellation fee: {2}.", fmt.money(q.refund_amount, q.currency), q.refund_percent, fmt.money(q.retained_amount, q.currency));
				} catch (e) {
					box.className = "notice notice-error";
					box.textContent = e.message;
				}
			}
			$$(".check-list input", back).forEach((i) => i.addEventListener("change", quote));
			quote();
			$("[data-confirm]", back).addEventListener("click", async (e) => {
				const tickets = !pending && active.length > 1 ? chosen() : null;
				if (tickets && !tickets.length) return;
				setLoading(e.currentTarget, true);
				try {
					const r = await api(
						API.cancel,
						{ booking_reference: current.ref, customer_phone: current.phone, tickets: tickets || undefined, reason: $("[data-reason]", back).value },
						{ post: true }
					);
					close();
					toast(r.refund_amount > 0 ? t("Cancelled. {0} will be refunded to you.", fmt.money(r.refund_amount, d.currency)) : t("Your booking was cancelled."), "success", 7000);
					lookup(current.ref, current.phone);
				} catch (err) {
					setLoading(e.currentTarget, false);
					toast(err.message, "error", 7000);
				}
			});
		}

		form.addEventListener("submit", (e) => {
			e.preventDefault();
			const phone = normalizePhone(form.elements.phone.value) || form.elements.phone.value.trim();
			lookup(form.elements.ref.value, phone);
		});
		$("[data-recent]").addEventListener("click", (e) => {
			const b = e.target.closest("[data-recent-i]");
			if (!b) return;
			const r = store.get("localStorage", "edx-recent", [])[Number(b.dataset.recentI)];
			if (r) {
				form.elements.ref.value = r.ref;
				form.elements.phone.value = r.phone;
				lookup(r.ref, r.phone);
			}
		});
		renderRecent();
		if (prefill.ref) form.elements.ref.value = prefill.ref;
		if (prefill.phone) form.elements.phone.value = prefill.phone;
		if (prefill.ref && prefill.phone) lookup(prefill.ref, normalizePhone(prefill.phone) || prefill.phone);
	}

	// ------------------------------------------------------------------ agencies

	function initAgencies() {
		const all = window.EDX_AGENCIES || [];
		const grid = $("[data-agencies]");
		const search = $("[data-agency-search]");
		let city = "";

		function openNow(a) {
			if (!a.opening_time || !a.closing_time) return null;
			const now = serverNow();
			const hm = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
			return hm >= a.opening_time && hm < a.closing_time;
		}

		function render() {
			const q = search.value.trim().toLowerCase();
			const list = all.filter(
				(a) => (!city || a.city === city) &&
					(!q || [a.city, a.branch_name, a.terminal_name, a.address].some((v) => String(v || "").toLowerCase().includes(q)))
			);
			if (!list.length) {
				grid.innerHTML = `<p class="muted">${esc(t("No agency matches your search."))}</p>`;
				return;
			}
			grid.innerHTML = list
				.map((a) => {
					const open = openNow(a);
					const tel = String(a.telephone || "").replace(/\s/g, "");
					return `<article class="agency-card">
						<span class="city">${esc(a.city)}${a.region ? ` · ${esc(a.region)}` : ""}</span>
						<h3>${esc(a.branch_name)}</h3>
						<p>${ICONS.pin}<span>${esc(a.terminal_name)}${a.address ? `<br>${esc(a.address)}` : ""}</span></p>
						${a.opening_time ? `<p>${ICONS.clock}<span>${esc(a.opening_time)} – ${esc(a.closing_time || "")} ${open === null ? "" : `<span class="tag ${open ? "tag-ok" : "tag-danger"}">${esc(open ? t("Open now") : t("Closed"))}</span>`}</span></p>` : ""}
						<div class="agency-actions">
							${tel ? `<a class="btn btn-primary btn-sm" href="tel:${esc(tel)}">${esc(t("Call"))}</a>` : ""}
							${a.map_url ? `<a class="btn btn-ghost btn-sm" href="${esc(a.map_url)}" target="_blank" rel="noopener">${esc(t("Directions"))}</a>` : ""}
							<a class="btn btn-ghost btn-sm" href="${BASE}/search?from=${encodeURIComponent(a.city)}">${esc(t("Departures"))}</a>
						</div>
					</article>`;
				})
				.join("");
		}

		search.addEventListener("input", render);
		$("[data-agency-cities]").addEventListener("click", (e) => {
			const chip = e.target.closest(".chip");
			if (!chip) return;
			city = chip.dataset.value;
			$$(".chip", e.currentTarget).forEach((c) => c.classList.toggle("active", c === chip));
			render();
		});
		render();
	}

	// ------------------------------------------------------------------ boot

	document.addEventListener("DOMContentLoaded", () => {
		initCommon();
		const page = document.body.dataset.page;
		try {
			if (page === "search") initSearch();
			else if (page === "book") initBook();
			else if (page === "my-booking") initManage();
			else if (page === "agencies") initAgencies();
		} catch (e) {
			console.error(e); // eslint-disable-line no-console
			toast(t("Something went wrong. Please reload the page."), "error");
		}
	});
})();
