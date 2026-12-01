# Stage 19 Completion Report: Installable App, Offline Clock-in, Push Notifications and PDFs

**Release:** `v0.19.0` · **Date:** 29 Nov 2026 · **Status:** complete. Live push delivery and the browser's install prompt are unverified (§9).

## 1. Objectives

- **An installable app.** Most Ghanaian employees reach HR from a phone, often on patchy mobile data. HRMaster+ should install like an app, and an employee should be able to **clock in without a connection**.
- **Push notifications** on phones and computers.
- **Server-generated PDFs** for payslips and invoices. The payslip e-mail was deferred from Stage 17 and the invoice PDF from Stage 18.

The approach is a Progressive Web App (PWA) rather than separate native apps: one codebase, no app-store review, and updates on the next visit.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Install | `app/blueprints/pwa.py`: `/manifest.webmanifest` (standalone display, 192/512 and maskable icons, shortcuts for clock-in, leave and payslips), `/sw.js` (rendered from `templates/pwa/sw.js`, `Service-Worker-Allowed: /`, `no-cache`), `/offline`, `/favicon.ico`. Icons are generated into `static/img/pwa/`. `base.html` adds the manifest, Apple touch icon, `csrf-token` and an opaque per-user `hrm-user` tag |
| Service worker | Caches **static assets only** (stale-while-revalidate). Page navigations always go to the network; when offline they get the public offline page. Push and notification-click handlers. **No page holding personal data is ever cached**, which matters on shared phones |
| Offline clock-in | `OfflinePunch` model (client UUID, device time, received time, status, message, record). `attendance.clock()` accepts `at=` and `source="offline"`. `attendance.sync_offline()` sorts by time, is idempotent per UUID, and rejects punches older than 72 hours, more than 2 minutes in the future, or out of sequence, each with a reason. Endpoint: `POST /app/attendance/me/clock/sync` (JSON with CSRF header; 409 if the punches belong to another account on the device) |
| Client | `static/js/app.js`: registers the service worker; shows the install button on `beforeinstallprompt`; clock forms (`data-offline-clock`) save the punch on the phone when offline; the offline page offers Clock in/out and breaks; on reconnect it syncs, shows the outcome and refreshes; push enable/disable/test |
| Push | `PushSubscription` (endpoint, keys encrypted; endpoint hash unique; device label). `channels.send_push` uses **pywebpush** (VAPID); 404 and 410 remove the subscription. `notifications.notify` queues one `push` message per device in the existing outbox, so retries, the delivery log and privacy rules all apply. Endpoints: `/app/push/subscribe`, `/app/push/unsubscribe`, `/app/push/<id>/remove`, `/app/push/test`. CLI `flask pwa vapid-keys` |
| PDFs | `app/services/pdf.py` (**fpdf2**, DejaVu Sans embedded so "GH₵" and every Latin name render). `payslip_pdf` and `invoice_pdf`, with optional AES-128 password protection |
| Payslips | `payroll.payslip_file`; `GET /app/payroll/payslips/<id>.pdf` (permission-checked, audited, `no-store`); payroll settings "E-mail each employee their payslip as a PDF" and "Protect payslip PDFs with" (date of birth DDMMYYYY, staff number, or none) |
| Payslip e-mail | On approval, one e-mail per employee is queued with a **deferred attachment** (`{"generate": "payslip"}`). The PDF is built by the delivery job, not inside the approval request, so approving 300 payslips stays fast. The e-mail says *how* to open it, never the password |
| Invoices | `GET /app/billing/invoices/<id>.pdf` and the platform equivalent |
| Dependencies | `fpdf2==2.9.0`, `pywebpush==2.5.0` (pinned); fonts in `static/fonts` with the DejaVu licence |
| Deployment | `render.yaml`: `VAPID_*` for the web service and both cron jobs (the mailer sends push). `.env.example` and the README are updated |

### Offline clocking, step by step

1. **Recording the punch.** The employee opens *My attendance* (or the home clock card) while online at least once on that phone. The opaque `hrm-user` tag is remembered; no name or other personal data is stored.
   - With no connection, pressing *Clock in* keeps `{id, action, time}` on the phone. A banner says it will be sent later.
   - Opening any other page offline shows the **offline page**, which offers *Clock in / Clock out / Start break / End break* and lists punches waiting to sync.
2. **Syncing it.** Back online, any page sends the waiting punches. The server checks each one, applies it with the **phone's time**, and records it as `offline` (visible to supervisors in the record and audit details). The client shows "*n* clock actions recorded offline were sent", or the reasons any were refused, and suggests a correction.
3. **Retries are safe.** The same punch IDs return the same answers without changing anything.

## 3. Features implemented

- **Installable app:**
  - an "Install app" button in the user menu and on Notification settings, shown when the browser offers installation;
  - iPhone and Android instructions;
  - app shortcuts;
  - standalone display, theme colour and maskable icon.
- **Offline clock-in:** as described above, with a 72-hour window and audit of the device time.
- **Push notifications:**
  - Notification settings has a "Push notifications on this device" card (turn on, turn off, send a test) and a list of registered devices with *Remove*;
  - push follows the person's **in-app** choices per topic;
  - confidential topics show only "Update on a confidential matter", and pay amounts are never pushed.
- **Payslip PDF:**
  - "Download PDF" on the payslip and on *My payslips*;
  - the same layout as the on-screen payslip: employee details (masked SSNIT, TIN and account), earnings, deductions with the PAYE method, net pay, tax details, employer SSNIT, year to date and notes;
  - a "DRAFT — NOT FINAL" marker on runs that aren't approved;
  - protected with the organization's rule.
- **Payslips by e-mail:** optional per organization, sent when payroll is approved. The e-mail explains the password rule (for example "your date of birth as DDMMYYYY…"), and the employee's own "Pay" e-mail preference is respected.
- **Invoice PDF:** a tax invoice with seller and customer TIN, lines, VAT/NHIL/GETFund, total, status, payment reference and the Act 1151 wording.

## 4. Database changes

Migration `46c1ea28dc76`:
- **New tables:** `push_subscriptions` and `offline_punches`.
- **New columns:** `payroll_settings.email_payslips` (default false) and `payroll_settings.payslip_password` (default `dob`).
- **Changed constraint:** `outbound_messages` now accepts `channel = 'push'`. The downgrade removes push rows first.
- `attendance_records.source` may now be `offline`; it is a string column, so no change was needed.

Verified on SQLite and PostgreSQL 16: upgrade, check, downgrade, upgrade, check.

## 5. Test results

- **SQLite:** **347 passed** (337 plus 10 new in `tests/test_pwa.py`).
- **PostgreSQL 16:** **347 passed**.
- **Lint:** the new files pass ruff. The two unused-import warnings left in `attendance.py` were already there before this stage.

The new tests cover:
1. **Manifest:** standalone display, a maskable icon, and every icon reachable.
2. **Service worker:** the correct headers, the asset list, offline fallback, push handler, and that navigations are not cached.
3. **Offline page and meta tags:** the offline page is public; signed-in pages carry the user tag and CSRF meta; the sign-in page carries no user tag; `/favicon.ico` works.
4. **Offline sync:** punches arriving out of order are applied in time order, with `source="offline"` and the device time kept; a replay is idempotent (still two rows).
5. **Offline validation:** punches older than 72 hours, from the future or out of sequence are rejected with a reason; a punch tagged for another account gets **409**.
6. **Push delivery:**
   - subscribing records the device label ("Chrome on Android") and doesn't duplicate;
   - the exact payload is checked;
   - a confidential case shows no case number;
   - a **410** from the push service removes the device.
7. **Push devices:** unsubscribing works; when a device changes hands, the new user takes it over.
8. **VAPID:** `flask pwa vapid-keys` produces a 65-byte uncompressed P-256 public key.
9. **Payslip PDF:**
   - encrypted; the wrong password fails and the date of birth opens it;
   - text checks on the name, net pay, PAYE and SSNIT;
   - with no date of birth, the **staff number** opens it;
   - other employees are refused, and downloads are audited.
10. **Payslip e-mail:** only employees with accounts get one; the deferred attachment is built by `flask notifications deliver`; the e-mail explains the rule but **doesn't contain the password**; the PDF opens with the staff number.
11. **Invoice PDF:** "TAX INVOICE", the number, taxes, total and the **₵ sign** are present in the PDF text; another tenant gets 404.
12. **Password rules:** date of birth, staff number, none, and the fallback.

### Browser walkthrough

A Playwright walkthrough with Chrome ran against the production build (Gunicorn, PostgreSQL, production config, VAPID keys set). It covered:
- payroll PDF settings, then approving October 2026 payroll through the services;
- `flask notifications deliver` building and e-mailing the payslip PDF. The PDF **would not open without the password** (`pdftoppm` refused it) and opened with the date of birth; it was rendered to `341`;
- the invoice PDF downloaded from the UI and rendered (`342`);
- an employee on a 390px phone: *My payslips* and the PDF download; the service worker controlling the page;
- **going offline** (Playwright `set_offline`):
  - clock-in saved on the phone (`344`);
  - navigating offline showed the offline page (`345`);
  - a break started from it (`346`);
- **back online:** both punches synced and applied, the attendance record created with `source = offline`, and the page showing the break (`347`);
- the Notification settings push and install cards (`348`), and the HR attendance register (`349`).

Result: no failed requests and no horizontal overflow. Screenshots `docs/screenshots/340`–`349`.

Issues found in the walkthrough and fixed:
- **Invoice PDF:** a two-line item description was crossed by the row rule. Rows are now measured before drawing.
- **Hidden buttons showed anyway:** `[hidden]` was overridden by `.btn { display: … }`, so "Install app" showed even when the browser hadn't offered installation. A global `[hidden] { display: none !important; }` fixes it for every component.
- **Noisy logs:** fontTools logged every font subset at INFO; it is now quietened.
- **Missing icons:** `wifi-off`, `bell-off` and `file-down` were added to the sprite.
- **404 on `/favicon.ico`:** browsers request it when viewing JSON or PDF; it is now served.

## 6. Acceptance checklist

| Requirement | Status |
|---|---|
| Installable on phones (PWA) | ✅ manifest with 192/512/maskable icons, service worker with a fetch handler, standalone display, shortcuts; served over HTTPS in production |
| Offline clock-in | ✅ on the page or from the offline page; synced with the device time; idempotent; validated; marked offline |
| Push notifications | ✅ VAPID web push per device, following in-app preferences; privacy rules; dead devices removed |
| Payslip PDF | ✅ download, password protection by rule, audit |
| E-mailed payslips | ✅ optional; generated at send time; password never e-mailed |
| Invoice PDF | ✅ |
| Privacy on shared phones | ✅ no personal pages cached; punches tagged per account; device handover |
| Tests | ✅ 10 new; 347 total |

## 7. Decisions taken

1. **A PWA, not native apps.** It reaches Android, iPhone and desktop from one codebase, updates instantly and needs no store accounts. The trade-off is fewer native features on iPhone; push needs iOS 16.4 or later and the app added to the Home Screen.
2. **Cache only static files.** Caching HR pages would leave salary and personal details on phones that are often shared. Offline support is limited to what is safe and useful: clocking.
3. **Device time for offline punches**, within 72 hours and with no future times beyond a 2-minute clock skew. HR keeps oversight through the `offline` source, the stored receipt time and the audit trail.
4. **Push follows in-app preferences** rather than adding a fourth checkbox per topic. It is switched on or off per device, which is how people think about phone notifications.
5. **Payslip PDFs built at send time.** Approving payroll doesn't wait for hundreds of PDFs, and a retried e-mail reuses the built file. The file is encrypted at rest in the outbox.
6. **Password by date of birth** is the default because it is common practice for Ghanaian e-payslips and employees remember it. Staff number is the fallback; "none" is allowed but labelled "not recommended".

## 8. Security notes

- **Service worker:** same-origin only; it never caches navigations; notification clicks only open same-origin URLs.
- **Offline punches:** tied to an HMAC tag of the user ID (`SECRET_KEY`). The server rejects punches for another account and applies them only to the signed-in employee. UUIDs are unique, so a replay can't double-clock.
- **Push:** endpoints and keys are encrypted; payloads carry no confidential or pay details; VAPID private keys live only in the environment.
- **PDFs:** sent with `Cache-Control: no-store`; masked SSNIT, TIN and account numbers; downloads audited; AES-128 encryption with a random owner password.

## 9. Known limitations and next steps

| Item | Where it goes |
|---|---|
| **Push delivery to real browsers was not possible from this environment** (no route to the push services). The pywebpush integration follows the Web Push and VAPID standards, the payload, cleanup and privacy are tested, and the UI was exercised. After setting the VAPID keys, use "Send a test" on Notification settings to confirm on a real phone | At deployment |
| The browser's install prompt can't be triggered in automated Chrome. Installability rests on the manifest and service worker meeting the browser criteria, but no real installation was performed | Check on a phone after deploying |
| Offline support covers clocking only; other pages need a connection | By design (privacy) |
| No GPS or geofence check on offline or online clock-ins | With the API and devices work, or on request |
| Invoice PDFs are not yet attached to invoice e-mails (the e-mail links to the invoice, which has "Download PDF") | Small addition |
| No PDF for reports (they use print to PDF) | Later, if requested |

**Next: Stage 20 — public REST API, webhooks and accounting exports.**
