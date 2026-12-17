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
		returnTrips: "ednix_transport.api.website.return_trips",
		myReturnTrips: "ednix_transport.api.website.my_return_trips",
		myReturnSeats: "ednix_transport.api.website.my_return_seat_map",
		bookMyReturn: "ednix_transport.api.website.book_my_return",
	};
	const RT = C.round_trip || {};
	const ID_FORMATS = C.id_formats || [];

	// Same rules as booking/id_documents.py: spaces, dots and dashes removed, upper case.
	function normaliseIdNumber(type, value) {
		const v = (value || "").trim();
		return type === "Other" ? v.replace(/\s+/g, " ") : v.replace(/[\s.\-]/g, "").toUpperCase();
	}

	// Why an ID number does not fit its document type, or "" when it does.
	function idNumberError(type, value) {
		const f = ID_FORMATS.find((x) => x.type === type);
		if (!f) return "";
		let ok = true;
		try {
			ok = new RegExp(`^(?:${f.pattern})$`).test(normaliseIdNumber(type, value));
		} catch (e) {
			return ""; // the server checks it anyway
		}
		if (ok) return "";
		return t("This is not a valid {0} number. Expected: {1}.", f.label, f.hint) + (f.example ? ` ${t("Example: {0}.", f.example)}` : "");
	}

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
		/** Dates read dd-MM-yyyy everywhere; a weekday is put in front when asked for. */
		dmy(dt) {
			const d = fmt.parse(dt);
			if (!d || isNaN(d)) return "";
			const p = (n) => String(n).padStart(2, "0");
			return `${p(d.getDate())}-${p(d.getMonth() + 1)}-${d.getFullYear()}`;
		},
		dayMonth(dt) {
			return fmt.dmy(dt).slice(0, 5);
		},
		date(dt, opts) {
			const d = fmt.parse(dt);
			if (!d) return "";
			const weekday = opts ? opts.weekday : "long";
			if (!weekday) return fmt.dmy(d);
			const wd = d.toLocaleDateString(LOCALE, { weekday });
			return `${wd.charAt(0).toUpperCase()}${wd.slice(1)} ${fmt.dmy(d)}`;
		},
		dateTime(dt) {
			return `${fmt.dmy(dt)} · ${fmt.time(dt)}`;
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

	function extractMessage(body, fallback, status) {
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
			// Unexpected server errors (500) never show their technical text to customers.
			if (body && body.exception && status < 500)
				return String(body.exception).split(":").slice(1).join(":").trim() || fallback;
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
			throw new ApiError(extractMessage(body, fallback, res.status), res.status);
		}
		const msg = body && body.message;
		return msg && Object.prototype.hasOwnProperty.call(msg, "data") ? msg.data : msg;
	}

	// 410: the trip is no longer on sale. Reloading shows the "no available trip" page,
	// with the next departures on the same route.
	function tripGone(e) {
		if (!e || e.status !== 410) return false;
		toast(t("This trip is no longer available."), "error");
		setTimeout(() => location.reload(), 1200);
		return true;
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
		alert: '<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.5h.01"/></svg>',
		arrow: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>',
		check: '<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
		phone: '<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2" width="12" height="20" rx="2"/><path d="M10 18h4M9 9l2 2 4-4"/></svg>',
		clock: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
		seat: '<svg class="icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4h8a2 2 0 0 1 2 2v7H8a2 2 0 0 1-2-2z"/><path d="M5 13h13a2 2 0 0 1 2 2v2H5z"/></svg>',
		pin: '<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s7-7.2 7-12a7 7 0 1 0-14 0c0 4.8 7 12 7 12z"/><circle cx="12" cy="10" r="2.5"/></svg>',
	};

	// ------------------------------------------------------------------ common UI

	// Header that firms up on scroll, sections that reveal as they come into view,
	// and a floating "back to top" button.
	function initMotion() {
		const header = $(".site-header");
		const toTop = document.createElement("button");
		toTop.type = "button";
		toTop.className = "to-top";
		toTop.setAttribute("aria-label", t("Back to top"));
		toTop.innerHTML = ICONS.arrow;
		toTop.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
		document.body.appendChild(toTop);
		let ticking = false;
		const onScroll = () => {
			if (ticking) return;
			ticking = true;
			requestAnimationFrame(() => {
				const y = window.scrollY;
				if (header) header.classList.toggle("scrolled", y > 8);
				toTop.classList.toggle("show", y > window.innerHeight * 1.2);
				ticking = false;
			});
		};
		window.addEventListener("scroll", onScroll, { passive: true });
		onScroll();

		if (!("IntersectionObserver" in window)) return;
		const targets = $$(
			".section-head, .route-card, .steps li, .two-col > *, .faq details, .agency-card, .cta-inner, .policy-table, .pay-options-showcase, .contact-actions"
		).filter((el) => !el.closest(".hero"));
		const io = new IntersectionObserver(
			(entries) => {
				for (const entry of entries) {
					if (!entry.isIntersecting) continue;
					entry.target.classList.add("in");
					io.unobserve(entry.target);
				}
			},
			{ rootMargin: "0px 0px -8% 0px", threshold: 0.08 }
		);
		targets.forEach((el) => {
			const siblings = el.parentElement ? [...el.parentElement.children].filter((c) => targets.includes(c)) : [];
			const i = Math.max(0, siblings.indexOf(el));
			el.style.setProperty("--reveal-delay", `${Math.min(i, 5) * 0.07}s`);
			el.classList.add("reveal");
			io.observe(el);
		});
	}

	/**
	 * Browsers show <input type="date"> in their own locale (12/15/2026 on an English
	 * Windows). The site shows dd-mm-yyyy instead: the native text is hidden and the
	 * date is written over it, while the browser's own calendar picker is kept.
	 */
	function initDateFields(root = document) {
		const proto = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
		$$('input[type="date"]:not(.dmy)', root).forEach((input) => {
			const box = input.parentElement;
			if (!box) return;
			const text = document.createElement("span");
			text.className = "dmy-text";
			text.setAttribute("aria-hidden", "true");
			box.classList.add("dmy-box");
			box.appendChild(text);
			input.classList.add("dmy");
			const paint = () => {
				const v = proto.get.call(input);
				text.textContent = v ? fmt.dmy(`${v} 12:00:00`) : t("dd-mm-yyyy");
				text.classList.toggle("empty", !v);
			};
			// Scripts set .value directly (date chips, swaps): repaint on those too.
			Object.defineProperty(input, "value", {
				configurable: true,
				get: () => proto.get.call(input),
				set: (v) => {
					proto.set.call(input, v);
					paint();
				},
			});
			input.addEventListener("input", paint);
			input.addEventListener("change", paint);
			input.addEventListener("click", () => {
				try {
					if (input.showPicker) input.showPicker();
				} catch (e) {
					/* the browser's own picker still opens */
				}
			});
			paint();
		});
	}

	function initCommon() {
		initMotion();
		initDateFields();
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
		initCabins();
	}

	function isoDay(offset = 0) {
		const d = serverNow();
		d.setDate(d.getDate() + offset);
		return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
	}

	function addDaysIso(iso, days) {
		const d = fmt.parse(`${iso} 12:00:00`);
		d.setDate(d.getDate() + days);
		return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
	}

	/** "Valid until" of an open return bought for an outbound trip on `iso`. */
	const openValidUntil = (iso) => addDaysIso(String(iso).slice(0, 10), Number(RT.validity_days) || 90);

	// ------------------------------------------------------------------ seat cabin
	// A bus seen from above: driver and front door at the top, windows down both sides, the
	// aisle in the middle. Seats are chairs; taken ones show a person, chosen ones turn orange
	// with a tick. Filters (window, aisle, front) dim the other seats; a tooltip names each seat.

	const CHAIR = '<svg class="seat-chair" viewBox="0 0 40 40" aria-hidden="true" focusable="false"><rect class="seat-arm" x="1.5" y="15" width="5" height="18" rx="2.5"/><rect class="seat-arm" x="33.5" y="15" width="5" height="18" rx="2.5"/><rect class="seat-back" x="6" y="2" width="28" height="25" rx="7"/><rect class="seat-cushion" x="5" y="24" width="30" height="12" rx="5"/></svg>';
	const SEAT_BADGE = {
		check: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 8.4 2.6 2.6L12 5.6" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
		person: '<svg class="seat-person" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8" r="4" fill="currentColor"/><path d="M4.5 20.5c.8-4 3.8-6 7.5-6s6.7 2 7.5 6z" fill="currentColor"/></svg>',
		access: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="4.2" r="2" fill="currentColor"/><path d="M11 7.5v5.5h5l2.5 5M11 10h4.5M9 10.5a5.5 5.5 0 1 0 7 6.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
		star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9z" fill="currentColor"/></svg>',
	};
	const WHEEL = '<svg viewBox="0 0 48 48" aria-hidden="true" focusable="false"><circle cx="24" cy="24" r="19" fill="none" stroke="currentColor" stroke-width="4.5"/><circle cx="24" cy="24" r="5" fill="currentColor"/><path d="M5.5 21c6-3.5 11-4.5 18.5-4.5S36.5 17.5 42.5 21M24 29v13.5M19.5 27.5 9 37M28.5 27.5 39 37" fill="none" stroke="currentColor" stroke-width="4" stroke-linecap="round"/></svg>';

	/** "Seat 4 (Window)": the seat and where it is. */
	function seatName(seat) {
		const where = cint(seat.is_window) ? t("Window") : cint(seat.is_aisle) ? t("Aisle") : "";
		return where ? t("Seat {0} ({1})", seat.seat_number, where) : t("Seat {0}", seat.seat_number);
	}
	const cint = (v) => Number(v) || 0;
	const isPriority = (seat) => seat.seat_type === "Special";
	const isPremium = (seat) => seat.seat_type === "VIP" || seat.seat_type === "Premium";
	const seatBlocked = (btn) => btn.getAttribute("aria-disabled") === "true";

	/** Fills `mapEl` with the cabin. `selected` is a Map/Set of seat numbers; `mine` seats stay selectable. */
	function renderCabin(mapEl, data, selected, mine, currency, { showPrice = true } = {}) {
		const previous = $(".cabin", mapEl);
		const filter = previous ? previous.dataset.filter : "all";
		const rows = Number(data.rows) || Math.max(...data.seats.map((x) => x.row_number));
		const cols = Number(data.columns) || Math.max(...data.seats.map((x) => x.column_number));
		const frontRows = Math.max(1, Math.ceil(rows / 4));
		const taken = (seat) => !(seat.status === "Available" || mine.has(seat.seat_number));

		// Aisles: columns with no seat, except perhaps a bench across the back.
		let aisles = "";
		const aisleCols = new Set();
		for (let c = 1; c <= cols; c++) {
			const inCol = data.seats.filter((x) => x.column_number === c).map((x) => x.row_number);
			const firstSeat = inCol.length ? Math.min(...inCol) : rows + 1;
			if (firstSeat > Math.max(2, rows - 1)) {
				aisleCols.add(c);
				aisles += `<div class="cabin-aisle" style="grid-column:${c};grid-row:1 / ${firstSeat}" aria-hidden="true"><span>${esc(t("Aisle"))}</span></div>`;
			}
		}
		// Layouts that do not mark window and aisle seats: read them from the plan (outer
		// columns are by the windows, seats next to an aisle are aisle seats).
		if (!data.seats.some((x) => cint(x.is_window) || cint(x.is_aisle))) {
			for (const seat of data.seats) {
				seat.is_window = seat.column_number === 1 || seat.column_number === cols ? 1 : 0;
				seat.is_aisle = !seat.is_window && (aisleCols.has(seat.column_number - 1) || aisleCols.has(seat.column_number + 1)) ? 1 : 0;
			}
		}

		const prices = data.seats.filter((x) => !taken(x)).map((x) => Number(x.price || 0));
		const low = prices.length ? Math.min(...prices) : null;
		const high = prices.length ? Math.max(...prices) : null;
		const freeLabel = showPrice && low != null
			? t("Free ({0})", low === high ? fmt.money(low, currency) : t("from {0}", fmt.money(low, currency)))
			: t("Free");

		const seats = data.seats
			.map((seat) => {
				const busy = taken(seat);
				const sel = selected.has(seat.seat_number);
				const classes = ["seat"];
				if (sel) classes.push("selected");
				if (busy) classes.push("taken");
				if (cint(seat.is_window)) classes.push("is-window");
				if (cint(seat.is_aisle)) classes.push("is-aisle");
				if (seat.row_number <= frontRows) classes.push("is-front");
				if (isPriority(seat)) classes.push("priority");
				if (isPremium(seat)) classes.push("premium");
				const status = busy ? t("Taken") : sel ? t("Selected") : t("Free");
				const price = showPrice ? fmt.money(seat.price, currency) : "";
				const label = [seatName(seat), price, status].filter(Boolean).join(", ");
				const badge = isPriority(seat)
					? `<i class="seat-badge seat-badge-access">${SEAT_BADGE.access}</i>`
					: isPremium(seat) ? `<i class="seat-badge seat-badge-star">${SEAT_BADGE.star}</i>` : "";
				return `<button type="button" class="${classes.join(" ")}" style="grid-row:${seat.row_number};grid-column:${seat.column_number}"
					data-seat="${esc(seat.seat_number)}" data-price="${seat.price}" data-name="${esc(seatName(seat))}" data-price-label="${esc(price)}"
					aria-pressed="${sel}" aria-label="${esc(label)}"${busy ? ' aria-disabled="true"' : ""}>${CHAIR}<span class="seat-no">${busy ? SEAT_BADGE.person : esc(seat.seat_number)}</span>${badge}<i class="seat-tick">${SEAT_BADGE.check}</i></button>`;
			})
			.join("");

		const anyPriority = data.seats.some(isPriority);
		const anyPremium = data.seats.some(isPremium);
		const chip = (key, label) => `<button type="button" data-seat-filter="${key}" aria-pressed="${filter === key}">${esc(label)}</button>`;
		const right = data.driver_position === "Front-Right";

		mapEl.innerHTML = `
			<div class="cabin ${right ? "driver-right" : ""}" data-filter="${esc(filter || "all")}" style="--cols:${cols}">
				<div class="cabin-tools">
					<div class="cabin-filters" role="group" aria-label="${esc(t("Show seats"))}">
						${chip("all", t("All seats"))}${chip("window", t("Window"))}${chip("aisle", t("Aisle"))}${chip("front", t("Front seats"))}
					</div>
					<div class="cabin-legend">
						<span class="lg lg-free"><i></i>${esc(freeLabel)}</span>
						<span class="lg lg-sel"><i></i>${esc(t("Selected"))}</span>
						<span class="lg lg-taken"><i></i>${esc(t("Taken"))}</span>
						${anyPriority ? `<span class="lg lg-prio"><i>${SEAT_BADGE.access}</i>${esc(t("Priority / reduced mobility"))}</span>` : ""}
						${anyPremium ? `<span class="lg lg-vip"><i>${SEAT_BADGE.star}</i>${esc(t("VIP / Premium"))}</span>` : ""}
					</div>
				</div>
				<div class="cabin-bus">
					<div class="cabin-front">
						<span class="cabin-wheel" title="${esc(t("Driver"))}">${WHEEL}</span>
						<span class="cabin-dir">${esc(t("Front"))} · ${esc(t("Direction of travel"))} <b aria-hidden="true">↑</b></span>
					</div>
					<span class="cabin-door cabin-door-front" aria-hidden="true"></span>
					<span class="cabin-door cabin-door-rear" aria-hidden="true"></span>
					<div class="cabin-body">
						<span class="cabin-side" aria-hidden="true"><span>${esc(t("Window"))}</span></span>
						<div class="cabin-grid" style="--cols:${cols};--rows:${rows}">${aisles}${seats}</div>
						<span class="cabin-side" aria-hidden="true"><span>${esc(t("Window"))}</span></span>
					</div>
				</div>
				<div class="seat-tip" role="tooltip" hidden></div>
			</div>`;
	}

	/** Filters, tooltip and its updates for every cabin on the page (wired once). */
	function initCabins() {
		document.addEventListener("click", (e) => {
			const chip = e.target.closest("[data-seat-filter]");
			if (!chip) return;
			const cabin = chip.closest(".cabin");
			cabin.dataset.filter = chip.dataset.seatFilter;
			$$("[data-seat-filter]", cabin).forEach((b) => b.setAttribute("aria-pressed", String(b === chip)));
		});
		let tipFor = null;
		function showTip(seat) {
			const cabin = seat.closest(".cabin");
			const tip = cabin && $(".seat-tip", cabin);
			if (!tip || !seat.isConnected) return;
			tipFor = seat;
			const kind = seat.classList.contains("taken") ? "taken" : seat.classList.contains("selected") ? "sel" : "free";
			const status = { taken: t("Taken"), sel: t("Selected"), free: t("Free") }[kind];
			tip.innerHTML = `<strong>${esc(seat.dataset.name)}</strong>${seat.dataset.priceLabel ? `<span>${esc(seat.dataset.priceLabel)}</span>` : ""}<em class="tip-${kind}">${esc(status)}</em>`;
			tip.hidden = false;
			const c = cabin.getBoundingClientRect();
			const r = seat.getBoundingClientRect();
			const w = tip.offsetWidth;
			const left = Math.max(4, Math.min(r.left - c.left + r.width / 2 - w / 2, c.width - w - 4));
			tip.style.left = `${left}px`;
			tip.style.top = `${r.top - c.top - tip.offsetHeight - 8}px`;
		}
		const hideTip = () => {
			tipFor = null;
			$$(".seat-tip").forEach((x) => (x.hidden = true));
		};
		let tipTimer = null;
		document.addEventListener("pointerover", (e) => {
			// On touch screens the tooltip only follows a tap (below), then fades.
			if (e.pointerType === "touch") return;
			const seat = e.target.closest && e.target.closest(".cabin .seat");
			if (seat) {
				if (seat !== tipFor) showTip(seat);
			} else if (tipFor) hideTip();
		});
		document.addEventListener("focusin", (e) => {
			const seat = e.target.closest && e.target.closest(".cabin .seat");
			if (seat && lastPointer !== "touch") showTip(seat);
			else if (!seat && tipFor) hideTip();
		});
		// After a click the seat changed state: show the new one.
		document.addEventListener("click", (e) => {
			const seat = e.target.closest(".cabin .seat");
			if (!seat) return;
			requestAnimationFrame(() => showTip(seat));
			clearTimeout(tipTimer);
			if (lastPointer === "touch") tipTimer = setTimeout(hideTip, 1600);
		});
		let lastPointer = "mouse";
		document.addEventListener("pointerdown", (e) => (lastPointer = e.pointerType), { passive: true });
		window.addEventListener("scroll", () => tipFor && hideTip(), { passive: true });
	}

	function initSearchForm(form) {
		const from = $("[name=from]", form);
		const to = $("[name=to]", form);
		const date = $("[name=date]", form);
		const retField = $("[data-return-field]", form);
		const retDate = $("[data-ret-date]", form);
		const retOpen = $("[data-ret-open]", form);
		const retHidden = $('[name="ret"]', form);
		date.min = isoDay(0);
		if (!date.value || date.value < date.min) date.value = date.min;
		// --- cities: a drop-down list under each field (a datalist only shows as a keyboard
		// suggestion on phones). The city chosen in one field is not offered in the other.
		let allCities = [];
		try {
			allCities = JSON.parse(form.dataset.cities || "[]");
		} catch (e) {
			allCities = [];
		}
		const same = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();
		const fold = (v) => v.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
		const cityOf = (value) => allCities.find((c) => same(c, value)) || value.trim();
		const touch = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
		const combos = [];

		function cityCombo(input, other, role) {
			const box = input.closest(".input-icon");
			box.classList.add("city-combo");
			const listId = `${input.id}-list`;
			input.setAttribute("role", "combobox");
			input.setAttribute("aria-autocomplete", "list");
			input.setAttribute("aria-expanded", "false");
			input.setAttribute("aria-controls", listId);
			// Phones: tapping opens the list without the keyboard covering it.
			if (touch) input.setAttribute("inputmode", "none");
			box.insertAdjacentHTML(
				"beforeend",
				`<button type="button" class="combo-toggle" tabindex="-1" aria-label="${esc(t("Show cities"))}" aria-controls="${listId}"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="m6 9 6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
				<ul class="city-menu" id="${listId}" role="listbox" aria-label="${esc(role === "from" ? t("Departure city") : t("Destination city"))}" hidden></ul>`
			);
			const menu = $(".city-menu", box);
			const toggle = $(".combo-toggle", box);
			let active = -1;
			let filtering = false;

			function nextTrip(city) {
				if (!other.value.trim()) return "";
				const key = role === "to" ? `${cityOf(other.value)}|${city}` : `${city}|${cityOf(other.value)}`;
				const days = (C.trip_dates && C.trip_dates.routes[key]) || [];
				const next = days.find((d) => d >= isoDay(0));
				return next ? t("Next: {0}", chipLabel(next)) : t("No trip planned");
			}
			function options() {
				const q = filtering ? fold(input.value) : "";
				return allCities.filter((c) => !(other.value.trim() && same(c, other.value)) && (!q || fold(c).includes(q)));
			}
			function render() {
				const list = options();
				active = Math.min(active, list.length - 1);
				menu.innerHTML = list.length
					? list
						.map((c, i) => {
							const hint = nextTrip(c);
							const none = hint === t("No trip planned");
							return `<li role="option" id="${listId}-${i}" data-city="${esc(c)}" aria-selected="${same(c, input.value)}" class="${i === active ? "active" : ""} ${none ? "no-trip" : ""}">
								<span>${esc(c)}</span>${hint ? `<small>${esc(hint)}</small>` : ""}</li>`;
						})
						.join("")
					: `<li class="city-empty" aria-disabled="true">${esc(t("No matching city"))}</li>`;
				if (active >= 0) input.setAttribute("aria-activedescendant", `${listId}-${active}`);
				else input.removeAttribute("aria-activedescendant");
				if (!menu.hidden) place();
			}
			// Keep the list fully visible: open it below the field when it fits,
			// above when a clipping container (the home hero) would cut it off,
			// and shorten it as a last resort.
			function place() {
				menu.classList.remove("drop-up");
				menu.style.maxHeight = "";
				const field = box.getBoundingClientRect();
				let top = 0;
				// The page can scroll, so only a clipping container limits the bottom.
				let bottom = Infinity;
				const header = $(".site-header");
				if (header) top = Math.max(top, header.getBoundingClientRect().bottom);
				for (let el = box.parentElement; el && el !== document.body; el = el.parentElement) {
					const ov = getComputedStyle(el).overflowY;
					if (ov !== "visible") {
						const r = el.getBoundingClientRect();
						top = Math.max(top, r.top);
						bottom = Math.min(bottom, r.bottom);
					}
				}
				const gap = 12;
				const below = bottom - field.bottom - gap;
				const above = field.top - top - gap;
				const need = menu.scrollHeight + 2;
				if (need <= below) return;
				const up = need <= above || above > below;
				if (up) menu.classList.add("drop-up");
				const room = up ? above : below;
				if (need > room) menu.style.maxHeight = `${Math.max(132, room)}px`;
			}
			function open() {
				combos.forEach((c) => c !== self && c.close());
				render();
				menu.hidden = false;
				box.classList.add("open");
				place();
				input.setAttribute("aria-expanded", "true");
				const chosen = $('[aria-selected="true"]', menu);
				if (chosen) chosen.scrollIntoView({ block: "nearest" });
			}
			function close() {
				menu.hidden = true;
				box.classList.remove("open");
				input.setAttribute("aria-expanded", "false");
				input.removeAttribute("aria-activedescendant");
				active = -1;
				filtering = false;
			}
			function choose(city) {
				input.value = city;
				input.removeAttribute("aria-invalid");
				close();
				input.dispatchEvent(new Event("change", { bubbles: true }));
				// Go straight to the next empty field.
				if (role === "from" && !other.value.trim()) setTimeout(() => other.focus(), 0);
			}
			input.addEventListener("focus", open);
			input.addEventListener("click", () => menu.hidden && open());
			input.addEventListener("input", () => {
				filtering = true;
				active = 0;
				if (menu.hidden) open();
				else render();
			});
			input.addEventListener("keydown", (e) => {
				const items = $$("[data-city]", menu);
				if (e.key === "ArrowDown" || e.key === "ArrowUp") {
					e.preventDefault();
					if (menu.hidden) return open();
					active = (active + (e.key === "ArrowDown" ? 1 : -1) + items.length) % Math.max(items.length, 1);
					render();
					const el = $(".active", menu);
					if (el) el.scrollIntoView({ block: "nearest" });
				} else if (e.key === "Enter" && !menu.hidden && items[active]) {
					e.preventDefault();
					choose(items[active].dataset.city);
				} else if (e.key === "Escape" && !menu.hidden) {
					e.preventDefault();
					close();
				} else if (e.key === "Tab" && !menu.hidden) {
					// Typed a city in full: keep it as written in the list.
					const match = allCities.find((c) => same(c, input.value));
					if (match && match !== input.value) input.value = match;
					close();
				}
			});
			// pointerdown + preventDefault keeps the focus in the field while choosing.
			menu.addEventListener("pointerdown", (e) => e.preventDefault());
			menu.addEventListener("click", (e) => {
				const li = e.target.closest("[data-city]");
				if (li) choose(li.dataset.city);
			});
			toggle.addEventListener("pointerdown", (e) => e.preventDefault());
			toggle.addEventListener("click", () => {
				if (menu.hidden) {
					input.focus();
					open();
				} else close();
			});
			input.addEventListener("blur", () => setTimeout(() => {
				if (document.activeElement !== input) {
					const match = allCities.find((c) => same(c, input.value));
					if (match && match !== input.value) {
						input.value = match;
						input.dispatchEvent(new Event("change", { bubbles: true }));
					}
					close();
				}
			}, 120));
			const self = { close, input };
			combos.push(self);
			return self;
		}
		cityCombo(from, to, "from");
		cityCombo(to, from, "to");
		document.addEventListener("pointerdown", (e) => {
			if (!form.contains(e.target)) combos.forEach((c) => c.close());
		});
		function syncCities() {
			/* the lists are built when they open */
		}

		// --- dates: the next days with trips on the chosen route (or on any route).
		const tripDates = C.trip_dates || { routes: {}, any: [] };
		const chips = $("[data-date-chips]", form);
		function routeDates() {
			if (!from.value.trim() || !to.value.trim()) return null;
			return tripDates.routes[`${cityOf(from.value)}|${cityOf(to.value)}`] || [];
		}
		function chipLabel(iso) {
			if (iso === isoDay(0)) return t("Today");
			if (iso === isoDay(1)) return t("Tomorrow");
			const d = fmt.parse(`${iso} 12:00:00`);
			const wd = d.toLocaleDateString(LOCALE, { weekday: "short" }).replace(".", "");
			return `${wd.charAt(0).toUpperCase()}${wd.slice(1)} ${fmt.dayMonth(d)}`;
		}
		function renderChips() {
			if (!chips) return;
			const route = routeDates();
			const days = (route === null ? tripDates.any : route).filter((d) => d >= isoDay(0)).slice(0, 3);
			if (!days.length) {
				chips.innerHTML = route === null ? "" : `<span class="date-chips-none">${esc(t("No upcoming trips on this route"))}</span>`;
				return;
			}
			chips.innerHTML = days
				.map(
					(d) =>
						`<button type="button" data-date="${d}" class="${d === date.value ? "active" : ""}" aria-pressed="${d === date.value}" title="${esc(fmt.date(d + " 12:00:00"))}">${esc(chipLabel(d))}</button>`
				)
				.join("");
		}
		if (chips) {
			chips.addEventListener("click", (e) => {
				const b = e.target.closest("[data-date]");
				if (!b) return;
				date.value = b.dataset.date;
				syncReturn();
				renderChips();
			});
		}
		/** On a route change, jump to the closest day that has a trip with free seats. */
		function pickClosestDate() {
			const route = routeDates();
			const next = route && route.find((d) => d >= isoDay(0));
			if (next && next !== date.value) {
				date.value = next;
				syncReturn();
				date.classList.remove("flash");
				void date.offsetWidth;
				date.classList.add("flash");
			}
			renderChips();
		}
		let lastRoute = `${cityOf(from.value)}|${cityOf(to.value)}`;
		function onCityChange() {
			if (from.value.trim() && to.value.trim() && same(from.value, to.value)) {
				to.setAttribute("aria-invalid", "true");
			} else {
				to.removeAttribute("aria-invalid");
			}
			syncCities();
			const key = `${cityOf(from.value)}|${cityOf(to.value)}`;
			if (key === lastRoute) return renderChips();
			lastRoute = key;
			pickClosestDate();
		}
		[from, to].forEach((input) => {
			input.addEventListener("change", onCityChange);
			// Choosing from the list fires "input" with the whole city name.
			input.addEventListener("input", () => {
				if (allCities.some((c) => same(c, input.value))) onCityChange();
			});
		});
		$("[data-swap]", form).addEventListener("click", () => {
			[from.value, to.value] = [to.value, from.value];
			onCityChange();
		});
		syncCities();
		renderChips();
		const isRound = () => {
			const r = $('[name="trip"]:checked', form);
			return !!r && r.value === "round";
		};
		function syncReturn() {
			if (!retField) return;
			const round = isRound();
			retField.hidden = !round;
			form.classList.toggle("is-round", round);
			const sw = $("[data-trip-switch]", form);
			if (sw) sw.classList.toggle("is-round", round);
			retDate.min = date.value || isoDay(0);
			if (retDate.value && retDate.value < retDate.min) retDate.value = retDate.min;
			retDate.disabled = !!(retOpen && retOpen.checked);
		}
		$$('[name="trip"]', form).forEach((r) => r.addEventListener("change", syncReturn));
		if (retOpen) retOpen.addEventListener("change", syncReturn);
		date.addEventListener("change", () => {
			syncReturn();
			renderChips();
		});
		syncReturn();
		form.addEventListener("submit", (e) => {
			if (from.value.trim() && from.value.trim().toLowerCase() === to.value.trim().toLowerCase()) {
				e.preventDefault();
				toast(t("Departure and destination must be different."), "error");
				to.focus();
				return;
			}
			if (!retField) return;
			if (!isRound()) {
				retHidden.disabled = true;
				return;
			}
			retHidden.disabled = false;
			if (retOpen && retOpen.checked) {
				retHidden.value = "open";
			} else if (retDate.value) {
				retHidden.value = retDate.value;
			} else {
				e.preventDefault();
				toast(t("Choose a return date, or an open return."), "error");
				retDate.focus();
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
						<span class="day">${esc(fmt.dayMonth(day))}</span>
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
			const roundQuery = state.trip === "round" ? `&trip=round&ret=${encodeURIComponent(state.ret || "")}` : "";
			const href = `${BASE}/book/${encodeURIComponent(tr.name)}?pax=${state.pax || 1}${roundQuery}`;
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

		function renderResults(quiet = false) {
			// A quiet refresh must not replay the cards' entrance animation.
			if (quiet) results.dataset.quiet = "1";
			else delete results.dataset.quiet;
			let trips = (state.trips || []).slice();
			if (state.filters.period) trips = trips.filter((tr) => periodOf(tr.departure_time) === state.filters.period);
			if (state.filters.cls) trips = trips.filter((tr) => tr.classes.some((c) => c.travel_class === state.filters.cls));
			const key = { price: (x) => x.price_from ?? Infinity, duration: (x) => x.duration_minutes, departure: (x) => x.departure_datetime }[state.sort];
			trips.sort((a, b) => (key(a) > key(b) ? 1 : key(a) < key(b) ? -1 : 0));
			trips.sort((a, b) => (!a.seats_left) - (!b.seats_left));

			const line = $("[data-summary-line]");
			if (line) {
				const count = (state.trips || []).length;
				const ret = state.trip !== "round" ? "" : ` · ${state.ret === "open" ? t("Open return") : state.ret ? t("Return {0}", fmt.date(`${state.ret} 12:00:00`, { day: "numeric", month: "short" })) : t("Round trip")}`;
				line.textContent = `${fmt.date(`${state.date} 12:00:00`)} · ${count === 1 ? t("1 departure") : t("{0} departures", count)} · ${state.pax > 1 ? t("{0} passengers", state.pax) : t("1 passenger")}${ret}`;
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
				syncJourney(false);
				renderStrip();
				renderClasses();
				renderResults(silent);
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

		// Trip type, chosen before the departure time: every "Select seats" link carries it.
		const journey = $("[data-journey]");
		function syncJourney(rerender) {
			if (!journey) return;
			const round = $('[name="journey"]:checked', journey).value === "round";
			const retBox = $("[data-journey-return]", journey);
			const retInput = $("[data-journey-ret]", journey);
			const retOpen = $("[data-journey-open]", journey);
			$("[data-trip-switch]", journey).classList.toggle("is-round", round);
			retBox.hidden = !round;
			retInput.min = state.date || isoDay(0);
			if (retInput.value && retInput.value < retInput.min) retInput.value = retInput.min;
			retInput.disabled = !!(retOpen && retOpen.checked);
			state.trip = round ? "round" : "oneway";
			state.ret = !round ? "" : retOpen && retOpen.checked ? "open" : retInput.value || "";
			if (round) {
				params.set("trip", "round");
				if (state.ret) params.set("ret", state.ret);
				else params.delete("ret");
			} else {
				params.delete("trip");
				params.delete("ret");
			}
			history.replaceState(null, "", `${location.pathname}?${params}`);
			$("[data-journey-hint]", journey).textContent = round
				? t("Step 1 of 2: choose your outbound departure. The return comes next.")
				: t("Choose your departure time, then your seats.");
			// Keep the "Modify search" form in step.
			const formRadio = $(`#modify-search [name="trip"][value="${state.trip}"]`);
			if (formRadio && !formRadio.checked) {
				formRadio.checked = true;
				formRadio.dispatchEvent(new Event("change", { bubbles: true }));
			}
			const formRet = $("#modify-search [data-ret-date]");
			if (formRet && state.ret && state.ret !== "open") formRet.value = state.ret;
			const formOpen = $("#modify-search [data-ret-open]");
			if (formOpen) formOpen.checked = state.ret === "open";
			if (rerender) renderResults();
		}
		if (journey) journey.addEventListener("change", () => syncJourney(true));
		syncJourney(false);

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
								<strong>${o.icon ? `<img src="${esc(o.icon)}" alt="" class="pay-logo" width="32" height="32">` : '<i class="dot"></i>'}${esc(o.label)}</strong>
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
					waitFor(tx, label, { fresh: true });
				} catch (err) {
					setLoading(btn, false);
					toast(err.message, "error", 7000);
				}
			});
		}

		/** Only https pages may be opened (the gateway's hosted payment page). */
		function safePageUrl(u) {
			try {
				const url = new URL(u);
				return url.protocol === "https:" ? url.href : null;
			} catch (e) {
				return null;
			}
		}

		async function waitFor(tx, label, { fresh = false } = {}) {
			const pageUrl = tx.checkout_url ? safePageUrl(tx.checkout_url) : null;
			if (pageUrl) {
				// The gateway (SasPay) wants the customer on its payment page.
				root.innerHTML = `
					<div class="pay-wait">
						<div class="phone-anim">${ICONS.phone}</div>
						<h3>${esc(t("Finish your payment on the secure payment page"))}</h3>
						<ol>
							<li>${esc(t("Open the payment page and pay {0} with {1}.", fmt.money(tx.amount, tx.currency), label || tx.payment_method))}</li>
							<li>${esc(t("You come back here automatically. Your tickets appear as soon as the payment is confirmed."))}</li>
						</ol>
						<div class="panel-actions"><span></span><a class="btn btn-primary" href="${esc(pageUrl)}" rel="noopener" data-pay-page>${esc(t("Open the payment page"))} ${ICONS.arrow}</a></div>
						<p class="small muted" data-pay-status>${esc(t("Waiting for confirmation…"))}</p>
					</div>`;
				if (fresh) setTimeout(() => location.assign(pageUrl), 1200);
			} else {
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
			}
			polling = true;
			const started = Date.now();
			let paidAt = 0;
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
				if (st.payment_status === "Successful" && !st.needs_review) {
					// Paid: the booking is being confirmed (tickets, invoice, payment entry).
					paidAt = paidAt || Date.now();
					const line = $("[data-pay-status]", root);
					if (line) line.textContent = t("Payment received. Issuing your tickets…");
					if (Date.now() - paidAt < 120000) continue;
				}
				if (st.payment_status === "Successful" || st.payment_status === "Under Review") {
					polling = false;
					root.innerHTML = `<div class="notice notice-info">${esc(t("We received your payment. Our team is confirming your booking and will contact you shortly."))}</div>`;
					return;
				}
				if (["Failed", "Expired", "Reversed"].includes(st.payment_status)) {
					polling = false;
					render();
					// Keep the method that was tried, so "try again" is one click.
					const tried = options.find((o) => o.label === tx.payment_method || o.label === st.payment_method);
					const radio = tried && $(`[name=pay-method][value="${tried.value}"]`, root);
					if (radio && !radio.checked) {
						radio.checked = true;
						renderBody();
					}
					const reason = st.message ? ` (${st.message})` : "";
					const text = st.customer_message || t("The payment did not go through{0}. You can try again or choose another method.", reason);
					const title = st.failure_kind === "insufficient_funds" ? t("Insufficient balance") : t("Payment not completed");
					$("[data-pay-body]", root).insertAdjacentHTML(
						"afterbegin",
						`<div class="notice notice-error pay-failed" role="alert">${ICONS.alert}<span><strong>${esc(title)}</strong><br>${esc(text)}</span></div>`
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

	// Shown on the ticket's status tag.
	const TICKET_STATUS = { Issued: "Valid", Open: "Open return", Cancelled: "Cancelled", Expired: "Expired", Boarded: "Boarded", Validated: "Validated" };

	/** One boarding-pass style ticket: a coloured stub, then a dark header and the trip. */
	function ticketCard(d, tk) {
		const trip = d.trip;
		const round = !!d.round_trip;
		const cancelled = tk.ticket_status === "Cancelled" || tk.ticket_status === "Expired";
		const open = tk.ticket_status === "Open";
		const tr = tk.trip || (tk.leg === "Return" ? null : trip);
		const fromCity = tr ? tr.from_city : (d.round_trip || {}).from_city || "";
		const toCity = tr ? tr.to_city : (d.round_trip || {}).to_city || "";
		const kind = round ? `${t("Round trip")} · ${tk.leg === "Return" ? t("Return") : t("Outbound")}` : t("One way");
		const valid = tr ? fmt.dmy(tr.departure_datetime) : tk.valid_until ? fmt.dmy(`${tk.valid_until} 12:00:00`) : "";
		const status = t(TICKET_STATUS[tk.ticket_status] || tk.ticket_status);
		const qr = tk.qr
			? `<img class="bt-qr-img" src="${tk.qr}" alt="${esc(t("QR code for ticket {0}", tk.name))}">`
			: `<div class="bt-qr-none">${ICONS.clock || ""}<span>${esc(open ? t("QR code once the return is booked") : t("No QR code"))}</span></div>`;
		return `<article class="ticket bticket ${cancelled ? "cancelled" : ""} ${open ? "ticket-open" : ""}">
			<aside class="bt-stub">
				<div class="bt-price"><small>${esc(t("Price"))}</small><strong>${esc(fmt.money(tk.total_amount, d.currency))}</strong></div>
				<div class="bt-bus"><small>${esc(t("Bus No."))}</small><strong>${esc(tr && tr.bus_code ? tr.bus_code : "—")}</strong>${tr && tr.bus_plate ? `<span>${esc(tr.bus_plate)}</span>` : ""}</div>
				<div class="bt-pair">
					<div><small>${esc(t("Seat"))}</small><strong>${esc(tk.seat_number || "—")}</strong></div>
					<div><small>${esc(t("Class"))}</small><strong>${esc(tk.travel_class || "—")}</strong></div>
				</div>
				<div class="bt-arrival">
					<small>${esc(t("Arrival"))}</small>
					<span>${tr ? `${esc(fmt.time(tr.estimated_arrival_datetime))}, ${esc(tr.to_city)}` : esc(toCity)}</span>
					<span>${esc(t("Booking {0}", d.booking_reference))}</span>
				</div>
			</aside>
			<div class="bt-main">
				<header class="bt-head">
					<div>
						<h3>${esc(t("Bus Ticket"))}</h3>
						<small>${esc(t("NO."))} ${esc(tk.name)}</small>
					</div>
					<div class="bt-valid"><small>${esc(open ? t("Valid until") : t("Valid"))}</small><strong>${esc(valid)}</strong></div>
				</header>
				<div class="bt-body">
					<div class="bt-qr">
						${qr}
						<span class="bt-class">${esc(t("{0} class", tk.travel_class || ""))}</span>
						<small>${esc(t("Ticket"))} ${esc(tk.name)}</small>
					</div>
					<div class="bt-route">
						<div><small>${esc(t("Depart"))}</small><strong>${esc(tr ? tr.from_terminal : fromCity)}</strong><span>${tr ? `${esc(tr.from_city)} · ${esc(fmt.time(tr.departure_datetime))}` : esc(t("Open return · date not chosen yet"))}</span></div>
						<span class="bt-line" aria-hidden="true"></span>
						<div><small>${esc(t("Arrive"))}</small><strong>${esc(tr ? tr.to_terminal : toCity)}</strong><span>${tr ? `${esc(tr.to_city)} · ${esc(fmt.time(tr.estimated_arrival_datetime))}` : ""}</span></div>
					</div>
					<div class="bt-pax">
						<div><small>${esc(t("Name"))}</small><strong>${esc(tk.passenger_name)}</strong></div>
						<div><small>${esc(t("Type"))}</small><span>${esc(kind)}</span></div>
						<span class="bt-status bt-status-${esc(String(tk.ticket_status).toLowerCase())}">${esc(status)}</span>
						<strong class="bt-seat">${esc(t("1 Person / Seat {0}", tk.seat_number || "—"))}</strong>
					</div>
				</div>
				${open ? `<p class="ticket-note">${esc(t("Choose your return trip online or at an agency, at least {0} h before departure. Your QR code appears once it is booked.", RT.cutoff_hours ?? 12))}</p>` : ""}
			</div>
		</article>`;
	}

	function ticketsHTML(d, { headline = true } = {}) {
		const trip = d.trip;
		const tickets = (d.tickets || []).map((tk) => ticketCard(d, tk)).join("");
		return `
			${headline ? `<div class="success-head"><div class="success-check">${ICONS.check}</div><h2>${esc(t("You're booked!"))}</h2><p class="muted">${esc(t("Show the QR code when boarding. Arrive 30 minutes before departure."))}</p></div>` : ""}
			<div class="ticket-grid">${tickets}</div>
			${(d.tickets || []).every((tk) => ["Cancelled", "Expired"].includes(tk.ticket_status)) ? "" : `<div class="ticket-actions">
				<button type="button" class="btn btn-ghost" data-print>${esc(t("Print or save as PDF"))}</button>
				<button type="button" class="btn btn-ghost" data-ics>${esc(t("Add to calendar"))}</button>
				<a class="btn btn-whatsapp" target="_blank" rel="noopener" href="https://wa.me/?text=${encodeURIComponent(t("My bus booking {0}: {1} → {2}, {3}. {4}", d.booking_reference, trip.from_city, trip.to_city, fmt.dateTime(trip.departure_datetime), `${location.origin}${BASE}/my-booking?ref=${d.booking_reference}`))}">${C.whatsapp_icon ? `<img src="${esc(C.whatsapp_icon)}" alt="" class="wa-logo" width="22" height="22">` : ""}${esc(t("Share on WhatsApp"))}</a>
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
		// One event per trip of the booking (outbound, and the return once it has a date).
		const trips = new Map([[d.trip.schedule, d.trip]]);
		for (const tk of d.tickets || []) {
			if (tk.trip && !["Cancelled", "Expired"].includes(tk.ticket_status)) trips.set(tk.trip.schedule, tk.trip);
		}
		const lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Ednix Transport//Booking//EN"];
		for (const trip of trips.values()) {
			lines.push(
				"BEGIN:VEVENT",
				`UID:${d.booking_reference}-${trip.schedule}@${location.hostname}`,
				`DTSTART:${stamp(trip.departure_datetime)}`,
				`DTEND:${stamp(trip.estimated_arrival_datetime)}`,
				`SUMMARY:${trip.from_city} → ${trip.to_city} (${d.booking_reference})`,
				`LOCATION:${trip.from_terminal}${trip.from_address ? ", " + trip.from_address.replace(/\n/g, " ") : ""}`,
				`DESCRIPTION:${location.origin}${BASE}/my-booking?ref=${d.booking_reference}`,
				"BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", "DESCRIPTION:Bus departure", "END:VALARM",
				"END:VEVENT"
			);
		}
		lines.push("END:VCALENDAR");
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
			// Trip type is chosen before the departure: one way, or a round trip whose return is
			// "Dated" (picked now) or "Open" (date chosen later).
			round: B.trip_type === "round",
			retMode: B.trip_type !== "round"
				? ""
				: ["Dated", "Open"].includes(saved.retMode) && (saved.retMode === "Dated" || RT.allow_open)
					? saved.retMode
					: B.ret === "open" && RT.allow_open ? "Open" : "Dated",
			retDate: saved.retDate || (B.ret && B.ret !== "open" ? B.ret : trip.date),
			retSearch: null,
			retTrip: saved.retTrip || null,
			retSeats: new Map(saved.retSeats || []),
			retHold: saved.retHold || null,
			retHoldUntil: saved.retHoldUntil || 0,
		};
		let refreshTimer = null;
		let holdTimer = null;

		const panels = $$("[data-panel]");
		const stepper = $$("[data-stepper] li");
		const summary = $("[data-summary]");
		const continueBtn = $("[data-seats-continue]");
		const save = () =>
			store.set("sessionStorage", key, {
				hold: state.hold, holdUntil: state.holdUntil, booking: state.booking, contact: state.contact,
				retMode: state.retMode, retDate: state.retDate, retTrip: state.retTrip, retSeats: [...state.retSeats.entries()],
				retHold: state.retHold, retHoldUntil: state.retHoldUntil,
			});
		const retHeld = () => !!(state.retHold && state.retHoldUntil > Date.now());

		function go(step) {
			state.step = step;
			const order = ["seats", "return", "passengers", "payment", "tickets"];
			panels.forEach((p) => (p.hidden = p.dataset.panel !== step));
			stepper.forEach((li, n) => {
				const i = order.indexOf(li.dataset.step);
				li.classList.toggle("active", li.dataset.step === step);
				li.classList.toggle("done", i < order.indexOf(step));
				$("span", li).textContent = n + 1;
			});
			summary.classList.toggle("no-action", step !== "seats");
			continueBtn.hidden = step !== "seats";
			clearInterval(refreshTimer);
			if (step === "seats") refreshTimer = setInterval(() => document.visibilityState === "visible" && loadSeats(true), 15000);
			window.scrollTo({ top: 0, behavior: "smooth" });
		}

		/** [label, price] rows of the return leg, as currently chosen. */
		function returnRows() {
			if (!state.round || !state.retMode) return [];
			if (state.retMode === "Open") {
				const classOf = new Map(state.seats.map((x) => [x.seat_number, x.seat_class]));
				const prices = B.open_return_prices || {};
				return [...state.selected.keys()].map((s) => [t("Open return · {0}", classOf.get(s) || trip.travel_class || ""), Number(prices[classOf.get(s)] ?? prices[trip.travel_class] ?? 0)]);
			}
			return [...state.retSeats.entries()].map(([s, price]) => [t("Return seat {0}", s), Number(price || 0)]);
		}

		function renderSummary() {
			const rows = $("[data-summary-rows]");
			const seats = [...state.selected.entries()];
			const ret = returnRows();
			const retTitle = state.round && state.retMode
				? `<div class="summary-sub"><dt>${esc(state.retMode === "Open" ? t("Open return") : state.retTrip ? t("Return · {0}", fmt.dateTime(state.retTrip.departure_datetime)) : t("Return"))}</dt><dd></dd></div>`
				: "";
			const seatInfo = new Map(state.seats.map((x) => [x.seat_number, x]));
			const tick = `<i class="sel-tick" aria-hidden="true">${SEAT_BADGE.check}</i>`;
			rows.innerHTML = (seats.length
				? seats.map(([s, price]) => `<div class="sel-row"><dt>${tick}<span>${esc(seatInfo.has(s) ? seatName(seatInfo.get(s)) : t("Seat {0}", s))}<small>${esc(fmt.money(price, trip.currency))}</small></span></dt><dd>${esc(fmt.money(price, trip.currency))}</dd></div>`).join("")
				: `<div><dt>${esc(t("No seat selected yet"))}</dt><dd></dd></div>`) +
				(ret.length || retTitle ? retTitle + ret.map(([label, price]) => `<div><dt>${esc(label)}</dt><dd>${esc(fmt.money(price, trip.currency))}</dd></div>`).join("") : "");
			const total = state.booking
				? state.booking.amount
				: seats.reduce((a, [, p]) => a + Number(p || 0), 0) + ret.reduce((a, [, p]) => a + p, 0);
			$("[data-summary-total]").textContent = total ? fmt.money(total, trip.currency) : "—";
			continueBtn.disabled = !seats.length;
			continueBtn.innerHTML = seats.length
				? `<span class="btn-long">${esc(t("Confirm and continue"))}</span><span class="btn-short">${esc(t("Continue"))}</span>`
				: esc(t("Select your seats"));
			const count = seats.length === 1 ? t("1 seat") : t("{0} seats", seats.length);
			const title = $("[data-summary-title]");
			if (title) title.textContent = seats.length ? t("Your selection ({0})", count) : t("Your selection");
			const countEl = $("[data-summary-count]");
			if (countEl) countEl.textContent = seats.length ? count : "";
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
				if (tripGone(e)) return;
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
			renderCabin(mapEl, data, state.selected, mine, trip.currency);
			renderSummary();
		}

		$("[data-seat-map]").addEventListener("click", (e) => {
			const btn = e.target.closest(".seat");
			if (!btn || seatBlocked(btn)) return;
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
			if (state.selected.has(s)) {
				btn.classList.add("pop");
				btn.addEventListener("animationend", () => btn.classList.remove("pop"), { once: true });
			}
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
					if (tripGone(e)) return;
					toast(e.status === 409 ? t("Sorry, one of these seats was just taken. Please choose again.") : e.message, "error", 6000);
					loadSeats(true);
					return;
				}
				setLoading(continueBtn, false);
			}
			if (state.round) {
				showReturn();
				return;
			}
			renderPassengers();
			go("passengers");
		});

		// ---- return (round trips)
		const retPanel = $('[data-panel="return"]');

		async function releaseReturnHold() {
			if (!state.retHold) return;
			const hold = state.retHold;
			state.retHold = null;
			state.retHoldUntil = 0;
			save();
			try {
				await api(API.release, { schedule: hold.schedule, hold_token: hold.hold_token }, { post: true });
			} catch (e) {
				/* it expires on its own */
			}
		}

		function showReturn() {
			renderReturnModes();
			renderReturnBody();
			if (state.retMode === "Dated" && !state.retSearch) loadReturnTrips(state.retDate);
			go("return");
		}

		function renderReturnModes() {
			const modes = [["Dated", t("Choose the return date"), t("Pick the trip and seats now.")]];
			if (RT.allow_open) modes.push(["Open", t("Open return"), t("Pay now, choose the date later (valid until {0}).", fmt.date(`${openValidUntil(trip.date)} 12:00:00`, { day: "numeric", month: "long", year: "numeric" }))]);
			$("[data-return-modes]", retPanel).innerHTML = modes
				.map(([v, title, sub]) => `<label class="mode-card ${state.retMode === v ? "active" : ""}"><input type="radio" name="ret_mode" value="${v}" ${state.retMode === v ? "checked" : ""}><span><strong>${esc(title)}</strong><small>${esc(sub)}</small></span></label>`)
				.join("");
		}

		function returnReady() {
			if (state.retMode !== "Dated") return true;
			return !!state.retTrip && state.retSeats.size === state.selected.size;
		}

		function renderReturnBody() {
			const body = $("[data-return-body]", retPanel);
			const next = $("[data-return-continue]", retPanel);
			if (state.retMode === "Open") {
				const total = returnRows().reduce((a, [, p]) => a + p, 0);
				body.innerHTML = `<div class="notice notice-info"><div>${esc(t("Your return ticket is paid with this booking. Book the return trip from My booking or at an agency, at least {0} h before it leaves.", RT.cutoff_hours ?? 12))}<br><strong>${esc(fmt.money(total, trip.currency))}</strong>${RT.discount_percent ? ` · ${esc(t("{0}% round-trip discount included", RT.discount_percent))}` : ""}</div></div>`;
			} else if (!state.retMode) {
				body.innerHTML = `<p class="muted">${esc(t("You are booking a one-way trip."))}</p>`;
			} else {
				const s = state.retSearch;
				const strip = s ? s.days.map((d) => `<button type="button" role="tab" class="date-pill ${d.trips ? "" : "none"}" data-ret-date="${d.date}" aria-selected="${d.date === s.date}">
						<span class="dow">${esc(fmt.parse(`${d.date} 12:00:00`).toLocaleDateString(LOCALE, { weekday: "short" }))}</span>
						<span class="day">${esc(fmt.dayMonth(fmt.parse(`${d.date} 12:00:00`)))}</span>
						<span class="price">${d.price_from != null ? esc(fmt.money(d.price_from, trip.currency)) : esc(t("No trips"))}</span>
					</button>`).join("") : "";
				const list = !s
					? '<div class="skeleton skeleton-card"></div>'
					: s.trips.length
						? s.trips.map((tr) => `<button type="button" class="return-trip ${state.retTrip && state.retTrip.name === tr.name ? "active" : ""}" data-ret-trip="${esc(tr.name)}" ${tr.seats_left < state.selected.size ? "disabled" : ""}>
							<span class="rt-time"><strong>${esc(tr.departure_time)}</strong> → ${esc(tr.arrival_time)}${tr.arrives_next_day ? "<sup>+1</sup>" : ""}</span>
							<span class="rt-where">${esc(tr.from_terminal)} · ${esc(fmt.duration(tr.duration_minutes))}</span>
							<span class="rt-seats">${esc(tr.seats_left < state.selected.size ? t("Full") : t("{0} seats", tr.seats_left))}</span>
							<span class="rt-price">${esc(fmt.money(tr.price_from, tr.currency))}</span>
						</button>`).join("")
						: `<p class="muted">${esc(t("No return trips on this day. Returns must leave at least {0} h from now and after you arrive.", RT.cutoff_hours ?? 12))}</p>`;
				body.innerHTML = `<div class="date-strip" role="tablist">${strip}</div>
					<div class="return-list">${list}</div>
					${state.retTrip ? `<div class="return-seats">
						<h3>${esc(t("Return seats"))} <small class="muted">${esc(t("Select {0} seat(s).", state.selected.size))}</small></h3>
						<div class="seat-map" data-ret-seat-map role="group" aria-label="${esc(t("Return seat map"))}"><div class="skeleton skeleton-map"></div></div>
					</div>` : ""}`;
				const active = $('.date-strip [aria-selected="true"]', body);
				if (active) active.scrollIntoView({ block: "nearest", inline: "center" });
				if (state.retTrip) loadReturnSeats();
			}
			next.disabled = !returnReady();
			renderSummary();
		}

		async function loadReturnTrips(date) {
			state.retSearch = null;
			renderReturnBody();
			try {
				state.retSearch = await api(API.returnTrips, { outbound: trip.name, date });
				state.retDate = state.retSearch.date;
				if (state.retTrip && !state.retSearch.trips.some((x) => x.name === state.retTrip.name) && state.retTrip.date === state.retDate) {
					state.retTrip = null;
					state.retSeats.clear();
				}
				save();
			} catch (e) {
				state.retSearch = { days: [], trips: [], date };
				toast(e.message, "error");
			}
			renderReturnBody();
		}

		async function loadReturnSeats() {
			const mapEl = $("[data-ret-seat-map]", retPanel);
			if (!mapEl || !state.retTrip) return;
			let data;
			try {
				data = await api(API.seatMap, { schedule: state.retTrip.name, return_of: trip.name });
			} catch (e) {
				mapEl.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
				return;
			}
			const mine = new Set(retHeld() && state.retHold.schedule === state.retTrip.name ? state.retHold.seats.map((x) => x.seat_number) : []);
			for (const seat of data.seats) {
				if (state.retSeats.has(seat.seat_number)) {
					if (seat.status !== "Available" && !mine.has(seat.seat_number)) state.retSeats.delete(seat.seat_number);
					else state.retSeats.set(seat.seat_number, seat.price);
				}
			}
			renderCabin(mapEl, data, state.retSeats, mine, trip.currency);
			if (!data.seats.some((x) => x.status === "Available" || mine.has(x.seat_number))) {
				mapEl.insertAdjacentHTML("beforebegin", `<div class="notice notice-warn">${esc(t("No free seat left on this trip. Choose another return trip."))}</div>`);
			}
			$("[data-return-continue]", retPanel).disabled = !returnReady();
			renderSummary();
		}

		if (retPanel) {
			retPanel.addEventListener("change", async (e) => {
				if (e.target.name !== "ret_mode") return;
				state.retMode = e.target.value;
				if (state.retMode !== "Dated") await releaseReturnHold();
				save();
				renderReturnModes();
				renderReturnBody();
				if (state.retMode === "Dated" && !state.retSearch) loadReturnTrips(state.retDate);
			});
			retPanel.addEventListener("click", (e) => {
				const pill = e.target.closest("[data-ret-date]");
				if (pill && (!state.retSearch || pill.dataset.retDate !== state.retSearch.date)) return loadReturnTrips(pill.dataset.retDate);
				const tripBtn = e.target.closest("[data-ret-trip]");
				if (tripBtn && !tripBtn.disabled) {
					const chosen = state.retSearch.trips.find((x) => x.name === tripBtn.dataset.retTrip);
					if (!state.retTrip || state.retTrip.name !== chosen.name) {
						state.retTrip = chosen;
						state.retSeats.clear();
						save();
					}
					renderReturnBody();
					const seatsBox = $(".return-seats", retPanel);
					if (seatsBox) seatsBox.scrollIntoView({ behavior: "smooth", block: "start" });
					return;
				}
				const seat = e.target.closest("[data-ret-seat-map] .seat");
				if (seat && !seatBlocked(seat)) {
					const s = seat.dataset.seat;
					if (state.retSeats.has(s)) state.retSeats.delete(s);
					else {
						if (state.retSeats.size >= state.selected.size) {
							if (state.selected.size === 1) state.retSeats.clear();
							else return toast(t("Select {0} seat(s).", state.selected.size), "error");
						}
						state.retSeats.set(s, Number(seat.dataset.price));
					}
					$$(".seat", $("[data-ret-seat-map]", retPanel)).forEach((b) => {
						const on = state.retSeats.has(b.dataset.seat);
						b.classList.toggle("selected", on);
						b.setAttribute("aria-pressed", String(on));
					});
					$("[data-return-continue]", retPanel).disabled = !returnReady();
					renderSummary();
				}
			});
			$("[data-return-back]", retPanel).addEventListener("click", async () => {
				clearInterval(holdTimer);
				await releaseHold();
				await loadSeats(false);
				go("seats");
			});
			$("[data-return-continue]", retPanel).addEventListener("click", async (e) => {
				if (!returnReady()) return;
				if (state.retMode === "Dated") {
					const seats = [...state.retSeats.keys()];
					const same = retHeld() && state.retHold.schedule === state.retTrip.name &&
						state.retHold.seats.map((x) => x.seat_number).sort().join() === seats.slice().sort().join();
					if (!same) {
						const btn = e.currentTarget;
						setLoading(btn, true);
						await releaseReturnHold();
						try {
							const hold = await api(API.hold, { schedule: state.retTrip.name, seat_numbers: seats }, { post: true });
							state.retHold = Object.assign(hold, { schedule: state.retTrip.name, order: seats });
							state.retHoldUntil = Date.now() + (policy.hold_minutes || 10) * 60000;
							save();
						} catch (err) {
							setLoading(btn, false);
							toast(err.status === 409 ? t("Sorry, one of these seats was just taken. Please choose again.") : err.message, "error", 6000);
							loadReturnSeats();
							return;
						}
						setLoading(btn, false);
					}
				} else {
					await releaseReturnHold();
				}
				renderPassengers();
				go("passengers");
			});
		}

		// ---- passengers
		function startHoldTimer() {
			clearInterval(holdTimer);
			const el = $("[data-hold-timer]");
			const tick = () => {
				const until = state.retMode === "Dated" && state.retHold ? Math.min(state.holdUntil, state.retHoldUntil) : state.holdUntil;
				const left = until - Date.now();
				if (left <= 0) {
					clearInterval(holdTimer);
					state.hold = null;
					state.retHold = null;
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
			const retSeats = returnSeatOrder();
			const prev = state.contact.passengers || {};
			$("[data-passenger-forms]", form).innerHTML = seats
				.map(
					(s, i) => `<fieldset class="pax-box" data-pax="${esc(s)}" data-pax-index="${i + 1}" data-ret-seat="${esc(retSeats[i] || "")}">
						<legend>${esc(t("Passenger {0}", i + 1))}<span class="seat-tag">${esc(s)}</span>${retSeats[i] ? `<span class="seat-tag seat-tag-return" title="${esc(t("Return seat {0}", retSeats[i]))}">↩ ${esc(retSeats[i])}</span>` : state.retMode === "Open" ? `<span class="seat-tag seat-tag-return">↩ ${esc(t("Open"))}</span>` : ""}</legend>
						<div class="form-grid">
							<label class="form-field"><span>${esc(t("Full name"))} *</span>
								<input name="full_name" required maxlength="140" autocomplete="${i === 0 ? "name" : "off"}" value="${esc((prev[s] || {}).full_name || "")}"></label>
							<label class="form-field"><span>${esc(t("Phone (optional)"))}</span>
								<input name="telephone" type="tel" inputmode="tel" value="${esc((prev[s] || {}).telephone || "")}"></label>
						</div>
						${i === 0 ? `<label class="checkbox"><input type="checkbox" data-same-as-contact> ${esc(t("I am this passenger"))}</label>` : ""}
						<div class="id-block">
							<p class="id-title">${esc(t("Identity document"))} *</p>
							<div class="form-grid">
								<label class="form-field"><span>${esc(t("ID type"))} *</span>
									<select name="identification_type" required>
										<option value=""></option>
										${ID_FORMATS.map((f) => `<option value="${esc(f.type)}" ${(prev[s] || {}).identification_type === f.type ? "selected" : ""}>${esc(f.label)}</option>`).join("")}
									</select></label>
								<label class="form-field"><span>${esc(t("ID number"))} *</span><input name="identification_number" required maxlength="60" autocomplete="off" autocapitalize="characters" spellcheck="false" value="${esc((prev[s] || {}).identification_number || "")}"></label>
							</div>
							<p class="id-hint small muted" data-id-hint aria-live="polite"></p>
						</div>
					</fieldset>`
				)
				.join("");
			for (const [k, v] of Object.entries(state.contact)) {
				const input = form.elements[k];
				if (input && typeof v === "string") input.value = v;
			}
			// Show the expected number format for the chosen document, and check it as soon as the
			// field is left.
			for (const box of $$("[data-pax]", form)) {
				const idType = $('[name="identification_type"]', box);
				const idNo = $('[name="identification_number"]', box);
				const hint = $("[data-id-hint]", box);
				const showHint = () => {
					const f = ID_FORMATS.find((x) => x.type === idType.value);
					hint.textContent = f ? `${t("Format")}: ${f.hint}${f.example ? ` · ${t("Example: {0}.", f.example)}` : ""}` : "";
					idNo.placeholder = (f && f.example) || "";
				};
				const check = () => {
					if (!idType.value || !idNo.value.trim()) return;
					const error = idNumberError(idType.value, idNo.value);
					idNo.setAttribute("aria-invalid", error ? "true" : "false");
					hint.classList.toggle("id-hint-bad", !!error);
					if (error) hint.textContent = error;
					else {
						idNo.value = normaliseIdNumber(idType.value, idNo.value);
						showHint();
					}
				};
				idType.addEventListener("change", () => {
					showHint();
					check();
				});
				idNo.addEventListener("blur", check);
				showHint();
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

		/** Return seats in the order they are given to passengers (the order they were picked). */
		function returnSeatOrder() {
			if (state.retMode !== "Dated" || !state.retHold) return [];
			const held = new Set(state.retHold.seats.map((x) => x.seat_number));
			const order = (state.retHold.order || []).filter((x) => held.has(x));
			return order.length === held.size ? order : [...held];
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
				const idType = $('[name="identification_type"]', box);
				const idNo = $('[name="identification_number"]', box);
				if (!idType.value) return invalid(idType, t("Choose the ID type of every passenger."));
				if (!idNo.value.trim()) return invalid(idNo, t("Enter the ID number of every passenger."));
				const idError = idNumberError(idType.value, idNo.value);
				if (idError) return invalid(idNo, `${t("Passenger {0}", box.dataset.paxIndex)}: ${idError}`);
				idNo.value = normaliseIdNumber(idType.value, idNo.value);
				const pax = {
					seat_number: box.dataset.pax,
					return_seat_number: box.dataset.retSeat || undefined,
					full_name: full.value.trim(),
					telephone: tel.value ? normalizePhone(tel.value) : normalized,
					identification_type: idType.value,
					identification_number: idNo.value.trim(),
				};
				passengers.push(pax);
				remembered[box.dataset.pax] = { full_name: pax.full_name, telephone: tel.value, identification_type: pax.identification_type, identification_number: pax.identification_number };
			}
			const agree = form.elements.accept_terms;
			if (agree && agree.required && !agree.checked) {
				$("[data-terms-box]", form).classList.add("terms-missing");
				return invalid(agree, t("Please read and accept the terms and conditions to continue."));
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
						accept_terms: agree && agree.checked ? 1 : 0,
						...(state.round && state.retMode
							? {
									journey_type: "Round Trip",
									return_mode: state.retMode,
									return_schedule: state.retMode === "Dated" ? state.retHold.schedule : undefined,
									return_hold_token: state.retMode === "Dated" ? state.retHold.hold_token : undefined,
								}
							: {}),
					},
					{ post: true }
				);
				clearInterval(holdTimer);
				state.retHold = null;
				state.booking = { ref: bk.booking_reference, phone: normalized, amount: bk.grand_total, currency: bk.currency, payment_deadline: bk.payment_deadline };
				state.hold = null;
				save();
				rememberBooking(bk.booking_reference, normalized, trip);
				showPayment();
			} catch (err) {
				if (err.status === 410) {
					state.hold = null;
					state.retHold = null;
					save();
					tripGone(err);
					return;
				}
				toast(err.message, "error", 7000);
				if (err.status === 409) {
					state.hold = null;
					state.retHold = null;
					state.retSearch = null;
					save();
					loadSeats(false);
					go("seats");
				}
			} finally {
				setLoading(btn, false);
			}
		});

		const agreeBox = $("[data-terms-box]");
		if (agreeBox) {
			$("input", agreeBox).addEventListener("change", (e) => {
				agreeBox.classList.toggle("terms-missing", !e.target.checked);
				e.target.removeAttribute("aria-invalid");
			});
		}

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
				if (state.round && state.retMode === "Dated" && !retHeld()) return showReturn();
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
				${returnPanelHTML(d)}
				${d.can_pay ? `<div class="panel"><h2>${esc(t("Complete your payment"))}</h2><div data-pay></div></div>` : ""}
				${d.tickets && d.tickets.length && d.booking_status !== "Pending Payment" ? `<div class="panel" data-tickets>${ticketsHTML(d, { headline: false })}</div>` : ""}
				${d.booking_status === "Cancelled" ? "" : `<div class="panel" data-no-print>
					<h2>${esc(t("Cancel"))}</h2>
					${d.cancellation.quote ? `<p class="muted">${esc(d.booking_status === "Pending Payment" ? t("Release your reserved seats. Nothing has been paid.") : d.cancellation.quote.refund_percent == null ? t("Each ticket is refunded according to how far away its own departure is.") : t("Cancel now and get {0}% back on cancelled tickets.", d.cancellation.quote.refund_percent))}</p><button type="button" class="btn btn-ghost" data-cancel>${esc(t("Cancel tickets"))}</button>` : `<p class="muted">${esc(d.cancellation.not_allowed_reason || t("This booking can no longer be cancelled online."))}</p>`}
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
			const ret = $("[data-book-return]", view);
			if (ret) ret.addEventListener("click", openReturn);
		}

		function returnPanelHTML(d) {
			const rt = d.round_trip;
			if (!rt || d.booking_status === "Cancelled") return "";
			const returns = (d.tickets || []).filter((x) => x.leg === "Return" && !["Cancelled", "Expired"].includes(x.ticket_status));
			if (!returns.length) return "";
			const booked = returns.find((x) => x.trip);
			const until = rt.valid_until ? fmt.date(`${rt.valid_until} 12:00:00`, { day: "numeric", month: "long", year: "numeric" }) : "";
			let text;
			if (d.booking_status === "Pending Payment") text = rt.return_mode === "Open" ? t("Open return: choose the date once the booking is paid.") : t("Your return is reserved with this booking.");
			else if (rt.open_tickets) text = t("Your return ({0} → {1}) is paid. Choose the trip before {2}, at least {3} h before it leaves.", rt.from_city, rt.to_city, until, rt.cutoff_hours);
			else if (booked) text = t("Return booked: {0}, seat(s) {1}.", fmt.dateTime(booked.trip.departure_datetime), returns.map((x) => x.seat_number).join(", "));
			else text = "";
			const action = rt.can_book ? t("Book my return") : rt.can_change ? t("Change my return") : "";
			const locked = !action && d.booking_status !== "Pending Payment" && returns.some((x) => x.ticket_status === "Issued" || x.ticket_status === "Open");
			return `<div class="panel return-panel" data-no-print>
				<h2>${esc(t("Return trip"))}</h2>
				<p>${esc(text)}</p>
				${action ? `<button type="button" class="btn btn-primary" data-book-return>${esc(action)}</button>` : ""}
				${locked ? `<p class="small muted">${esc(t("Returns can no longer be changed less than {0} h before departure.", rt.cutoff_hours))}</p>` : ""}
			</div>`;
		}

		function openReturn() {
			const { d } = current;
			const rt = d.round_trip;
			const count = rt.changeable_tickets.length;
			const st = { search: null, trip: null, seats: new Set(), hold: null };
			const back = document.createElement("div");
			back.className = "modal-backdrop";
			back.innerHTML = `<div class="modal modal-wide" role="dialog" aria-modal="true" aria-labelledby="ret-title">
				<h2 id="ret-title">${esc(rt.can_book ? t("Book my return") : t("Change my return"))}</h2>
				<p class="muted small">${esc(t("{0} → {1}", rt.from_city, rt.to_city))} · ${esc(t("Returns can be booked or changed up to {0} h before departure.", rt.cutoff_hours))}</p>
				<div data-ret-body><div class="skeleton skeleton-card"></div></div>
				<div class="modal-actions">
					<button type="button" class="btn btn-ghost" data-close>${esc(t("Close"))}</button>
					<button type="button" class="btn btn-primary" data-confirm disabled>${esc(t("Confirm return"))}</button>
				</div>
			</div>`;
			document.body.appendChild(back);
			const body = $("[data-ret-body]", back);
			const confirmBtn = $("[data-confirm]", back);
			const close = async () => {
				back.remove();
				if (st.hold) {
					try {
						await api(API.release, { schedule: st.hold.schedule, hold_token: st.hold.hold_token }, { post: true });
					} catch (e) {
						/* expires on its own */
					}
				}
			};
			$("[data-close]", back).addEventListener("click", close);
			back.addEventListener("click", (e) => e.target === back && close());

			function render() {
				const s = st.search;
				if (!s) {
					body.innerHTML = '<div class="skeleton skeleton-card"></div>';
					return;
				}
				const strip = s.days.map((x) => `<button type="button" role="tab" class="date-pill ${x.trips ? "" : "none"}" data-ret-date="${x.date}" aria-selected="${x.date === s.date}">
					<span class="dow">${esc(fmt.parse(`${x.date} 12:00:00`).toLocaleDateString(LOCALE, { weekday: "short" }))}</span>
					<span class="day">${esc(fmt.dayMonth(fmt.parse(`${x.date} 12:00:00`)))}</span>
					<span class="price">${esc(x.trips ? t("{0} trips", x.trips) : t("No trips"))}</span></button>`).join("");
				const list = s.trips.length
					? s.trips.map((tr) => `<button type="button" class="return-trip ${st.trip && st.trip.name === tr.name ? "active" : ""}" data-ret-trip="${esc(tr.name)}">
						<span class="rt-time"><strong>${esc(tr.departure_time)}</strong> → ${esc(tr.arrival_time)}</span>
						<span class="rt-where">${esc(tr.from_terminal)} · ${esc(fmt.duration(tr.duration_minutes))}</span>
						<span class="rt-seats">${esc(t("{0} seats", tr.seats_left))}</span>
						<span class="rt-price">${esc(t("Included"))}</span></button>`).join("")
					: `<p class="muted">${esc(t("No return trips on this day. Returns must leave at least {0} h from now and after you arrive.", rt.cutoff_hours))}</p>`;
				body.innerHTML = `<div class="date-strip" role="tablist">${strip}</div><div class="return-list">${list}</div>
					${st.trip ? `<div class="return-seats"><h3>${esc(t("Return seats"))} <small class="muted">${esc(t("Select {0} seat(s).", count))}</small></h3>
					<div class="seat-map" data-ret-seat-map><div class="skeleton skeleton-map"></div></div></div>` : ""}`;
				const active = $('.date-strip [aria-selected="true"]', body);
				if (active) active.scrollIntoView({ block: "nearest", inline: "center" });
				confirmBtn.disabled = !(st.trip && st.seats.size === count);
				if (st.trip) loadSeats();
			}

			async function load(date) {
				st.search = null;
				render();
				try {
					st.search = await api(API.myReturnTrips, { booking_reference: current.ref, customer_phone: current.phone, date }, { post: true });
				} catch (e) {
					body.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
					return;
				}
				render();
			}

			async function loadSeats() {
				const mapEl = $("[data-ret-seat-map]", body);
				let data;
				try {
					data = await api(API.myReturnSeats, { booking_reference: current.ref, customer_phone: current.phone, schedule: st.trip.name }, { post: true });
				} catch (e) {
					mapEl.innerHTML = `<div class="notice notice-error">${esc(e.message)}</div>`;
					return;
				}
				renderCabin(mapEl, data, st.seats, new Set(), d.currency, { showPrice: false });
				if (!data.seats.some((x) => x.status === "Available")) {
					mapEl.insertAdjacentHTML("beforebegin", `<div class="notice notice-warn" data-no-seat>${esc(t("No seat on this trip is covered by your return ticket (same class and fare). Choose another trip, or ask an agency."))}</div>`);
				}
			}

			body.addEventListener("click", (e) => {
				const pill = e.target.closest("[data-ret-date]");
				if (pill) return load(pill.dataset.retDate);
				const tripBtn = e.target.closest("[data-ret-trip]");
				if (tripBtn) {
					st.trip = st.search.trips.find((x) => x.name === tripBtn.dataset.retTrip);
					st.seats.clear();
					return render();
				}
				const seat = e.target.closest(".seat");
				if (seat && !seatBlocked(seat)) {
					const s = seat.dataset.seat;
					if (st.seats.has(s)) st.seats.delete(s);
					else if (st.seats.size < count) st.seats.add(s);
					else if (count === 1) {
						st.seats.clear();
						st.seats.add(s);
					}
					$$(".seat", body).forEach((b) => {
						b.classList.toggle("selected", st.seats.has(b.dataset.seat));
						b.setAttribute("aria-pressed", String(st.seats.has(b.dataset.seat)));
					});
					confirmBtn.disabled = st.seats.size !== count;
				}
			});

			confirmBtn.addEventListener("click", async () => {
				const seats = [...st.seats];
				setLoading(confirmBtn, true);
				try {
					const hold = await api(API.hold, { schedule: st.trip.name, seat_numbers: seats }, { post: true });
					st.hold = Object.assign(hold, { schedule: st.trip.name });
					await api(
						API.bookMyReturn,
						{
							booking_reference: current.ref,
							customer_phone: current.phone,
							schedule: st.trip.name,
							seat_numbers: seats,
							hold_token: hold.hold_token,
							tickets: rt.changeable_tickets,
						},
						{ post: true }
					);
					st.hold = null;
					back.remove();
					toast(t("Your return is booked: {0}.", fmt.dateTime(st.trip.departure_datetime)), "success", 7000);
					lookup(current.ref, current.phone);
				} catch (err) {
					setLoading(confirmBtn, false);
					toast(err.message, "error", 7000);
					if (st.hold) {
						try {
							await api(API.release, { schedule: st.hold.schedule, hold_token: st.hold.hold_token }, { post: true });
						} catch (e) {
							/* expires on its own */
						}
						st.hold = null;
					}
					st.seats.clear();
					render();
				}
			});
			load(null);
		}

		function openCancel() {
			const { d } = current;
			const active = (d.tickets || []).filter((x) => !["Cancelled", "Expired", "Boarded", "Validated"].includes(x.ticket_status));
			const cancellable = new Set(((d.cancellation.quote || {}).tickets || []).map((x) => x.ticket));
			const ticketLabel = (x) =>
				`${x.passenger_name} · ${d.round_trip ? `${x.leg === "Return" ? t("Return") : t("Outbound")} · ` : ""}${x.seat_number ? t("Seat {0}", x.seat_number) : t("Open return")}${x.trip ? ` · ${fmt.dateTime(x.trip.departure_datetime)}` : ""}`;
			const pending = d.booking_status === "Pending Payment";
			const back = document.createElement("div");
			back.className = "modal-backdrop";
			back.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="cancel-title">
				<h2 id="cancel-title">${esc(t("Cancel your trip"))}</h2>
				${!pending && active.length > 1 ? `<p>${esc(t("Choose the tickets to cancel:"))}</p><div class="check-list">${active.map((x) => `<label><input type="checkbox" value="${esc(x.name)}" ${cancellable.size && !cancellable.has(x.name) ? "disabled" : "checked"}> ${esc(ticketLabel(x))}</label>`).join("")}</div>` : ""}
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
					box.className = "notice notice-info";
					if (q.refund_percent != null) {
						box.textContent = t("Refund: {0} ({1}%). Kept as cancellation fee: {2}.", fmt.money(q.refund_amount, q.currency), q.refund_percent, fmt.money(q.retained_amount, q.currency));
					} else {
						box.innerHTML = `<div>${esc(t("Refund: {0}. Kept as cancellation fee: {1}.", fmt.money(q.refund_amount, q.currency), fmt.money(q.retained_amount, q.currency)))}<ul class="quote-lines">${q.tickets
							.map((r) => `<li>${esc(`${r.passenger_name} · ${r.leg === "Return" ? t("Return") : t("Outbound")}: ${r.refund_percent}% = ${fmt.money(r.refund_amount, q.currency)}`)}</li>`)
							.join("")}</ul></div>`;
					}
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
		if (prefill.ref && !prefill.phone) {
			// Back from a payment page: only the reference is in the URL; the phone is in this browser.
			const known = store.get("localStorage", "edx-recent", []).find((r) => r.ref === String(prefill.ref).toUpperCase());
			if (known) prefill.phone = known.phone;
		}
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

	// ------------------------------------------------------------------ ticket verification (QR scan)

	function initVerify() {
		const btn = $("[data-board]");
		if (!btn) return;
		btn.addEventListener("click", async () => {
			setLoading(btn, true);
			try {
				await api("ednix_transport.api.verification.confirm_boarding", { ticket: btn.dataset.ticket, key: btn.dataset.key }, { post: true });
				toast(t("Boarding confirmed."), "success");
				setTimeout(() => location.reload(), 700);
			} catch (e) {
				setLoading(btn, false);
				toast(e.message, "error", 7000);
			}
		});
	}

	// ------------------------------------------------------------------ ticket scanner

	// Verification link for a scanned code: the link printed in the QR code (opened on this site,
	// whatever host it names) or the older "EDNIX-TKT:<ticket>:<secret>" text.
	function scannedTicketLink(text, verifyBase) {
		text = (text || "").trim();
		let ticket = "";
		let key = "";
		if (/^https?:\/\//i.test(text)) {
			let url;
			try {
				url = new URL(text);
			} catch (e) {
				return null;
			}
			if (!/\/verify\/?$/.test(url.pathname)) return null;
			ticket = url.searchParams.get("t") || "";
			key = url.searchParams.get("k") || "";
		} else {
			const parts = text.split(":");
			if (parts.length === 3 && parts[0] === "EDNIX-TKT") [, ticket, key] = parts;
		}
		if (!ticket || !key || ticket.length > 140 || key.length > 200) return null;
		return `${verifyBase}?${new URLSearchParams({ t: ticket, k: key, scan: "1" })}`;
	}

	function initScan() {
		const root = $("[data-scanner]");
		if (!root) return;
		const verifyBase = root.dataset.verify;
		const video = $("[data-scan-video]", root);
		const view = $("[data-scan-view]", root);
		const status = $("[data-scan-status]", root);
		const startBtn = $("[data-scan-start]", root);
		const stopBtn = $("[data-scan-stop]", root);
		const fileInput = $("[data-scan-file]", root);
		const canvas = document.createElement("canvas");
		const ctx = canvas.getContext("2d", { willReadFrequently: true });
		let stream = null;
		let timer = null;
		let lastBad = "";
		let detector = null;
		let jsqr = null;

		// Phones buzz on a result; browsers only allow it once the page has been touched.
		const buzz = (pattern) => {
			const active = !navigator.userActivation || navigator.userActivation.hasBeenActive;
			if (navigator.vibrate && active) navigator.vibrate(pattern);
		};
		const say = (msg, tone = "") => {
			status.textContent = msg || "";
			status.className = `scan-status ${tone ? `scan-${tone}` : ""}`;
		};

		// The browser's own QR reader when it has one (fast), else the bundled jsQR decoder.
		async function decoder() {
			if (detector || jsqr) return;
			if ("BarcodeDetector" in window) {
				try {
					const formats = await window.BarcodeDetector.getSupportedFormats();
					if (formats.includes("qr_code")) {
						detector = new window.BarcodeDetector({ formats: ["qr_code"] });
						return;
					}
				} catch (e) {
					/* fall back to jsQR */
				}
			}
			if (!window.jsQR) {
				await new Promise((resolve, reject) => {
					const s = document.createElement("script");
					s.src = root.dataset.jsqr;
					s.onload = resolve;
					s.onerror = () => reject(new Error(t("The QR reader could not be loaded. Check your internet and try again.")));
					document.head.appendChild(s);
				});
			}
			jsqr = window.jsQR;
		}

		async function decode(source, width, height, maxSide = 720) {
			if (detector) {
				try {
					const codes = await detector.detect(source);
					if (codes.length) return codes[0].rawValue;
				} catch (e) {
					/* try jsQR below */
				}
				if (!window.jsQR) return null;
				jsqr = window.jsQR;
			}
			const scale = Math.min(1, maxSide / Math.max(width, height));
			canvas.width = Math.max(1, Math.round(width * scale));
			canvas.height = Math.max(1, Math.round(height * scale));
			ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
			const img = ctx.getImageData(0, 0, canvas.width, canvas.height);
			const code = jsqr(img.data, img.width, img.height, { inversionAttempts: "attemptBoth" });
			return code ? code.data : null;
		}

		function found(text) {
			const link = scannedTicketLink(text, verifyBase);
			if (!link) {
				if (text !== lastBad) {
					lastBad = text;
					say(t("This QR code is not a ticket."), "bad");
					buzz([60, 60, 60]);
				}
				return false;
			}
			stop();
			buzz(90);
			say(t("Ticket found. Opening…"), "ok");
			location.href = link;
			return true;
		}

		function stop() {
			clearTimeout(timer);
			timer = null;
			if (stream) stream.getTracks().forEach((track) => track.stop());
			stream = null;
			video.srcObject = null;
			view.hidden = true;
			startBtn.hidden = false;
			stopBtn.hidden = true;
		}

		async function tick() {
			if (!stream) return;
			if (video.readyState >= 2 && video.videoWidth) {
				try {
					const text = await decode(video, video.videoWidth, video.videoHeight);
					if (text && found(text)) return;
				} catch (e) {
					/* keep scanning */
				}
			}
			if (stream) timer = setTimeout(tick, 160);
		}

		async function start() {
			if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) {
				say(t("The live camera needs a secure (https) connection. Take a photo of the QR code instead."), "warn");
				return;
			}
			setLoading(startBtn, true);
			try {
				await decoder();
				stream = await navigator.mediaDevices.getUserMedia({
					video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
					audio: false,
				});
				video.srcObject = stream;
				await video.play().catch(() => {});
				view.hidden = false;
				startBtn.hidden = true;
				stopBtn.hidden = false;
				lastBad = "";
				say(t("Looking for a QR code…"));
				tick();
			} catch (e) {
				stop();
				const name = e && e.name;
				if (name === "NotAllowedError" || name === "SecurityError")
					say(t("Camera access was refused. Allow it in the browser settings, or take a photo of the QR code instead."), "warn");
				else if (name === "NotFoundError" || name === "OverconstrainedError")
					say(t("No camera found on this device. Choose a photo of the QR code instead."), "warn");
				else say((e && e.message) || t("The camera could not be started."), "warn");
			} finally {
				setLoading(startBtn, false);
			}
		}

		async function fromPhoto(file) {
			if (!file) return;
			stop();
			say(t("Reading the photo…"));
			try {
				await decoder();
				const url = URL.createObjectURL(file);
				const img = new Image();
				await new Promise((resolve, reject) => {
					img.onload = resolve;
					img.onerror = () => reject(new Error(t("This file is not an image.")));
					img.src = url;
				});
				let text = null;
				// Large photos are tried at a few sizes: small codes need detail, big ones less noise.
				for (const side of [1400, 900, 2000]) {
					text = await decode(img, img.naturalWidth, img.naturalHeight, side);
					if (text) break;
				}
				URL.revokeObjectURL(url);
				lastBad = "";
				if (!text) say(t("No QR code found in this photo. Take it closer, sharp and well lit."), "bad");
				else found(text);
			} catch (e) {
				say(e.message, "bad");
			} finally {
				fileInput.value = "";
			}
		}

		startBtn.addEventListener("click", start);
		stopBtn.addEventListener("click", () => {
			stop();
			say("");
		});
		fileInput.addEventListener("change", () => fromPhoto(fileInput.files[0]));
		document.addEventListener("visibilitychange", () => {
			if (document.hidden && stream) stop();
		});
		window.addEventListener("pagehide", stop);

		const lookup = $("[data-scan-lookup]", root);
		if (lookup) {
			lookup.addEventListener("submit", (ev) => {
				ev.preventDefault();
				const ticket = lookup.elements.ticket.value.trim().toUpperCase();
				if (ticket) location.href = `${verifyBase}?${new URLSearchParams({ t: ticket, scan: "1" })}`;
			});
		}

		// Straight to the camera where the browser allows it without a prompt being refused.
		if (window.isSecureContext && navigator.mediaDevices && navigator.permissions) {
			navigator.permissions
				.query({ name: "camera" })
				.then((p) => {
					if (p.state === "granted") start();
				})
				.catch(() => {});
		}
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
			else if (page === "verify") initVerify();
			else if (page === "scan") initScan();
		} catch (e) {
			console.error(e); // eslint-disable-line no-console
			toast(t("Something went wrong. Please reload the page."), "error");
		}
	});
})();
