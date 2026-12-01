# Stage 17 Completion Report: Notifications

**Release:** `v0.17.0` · **Date:** 29 Nov 2026 · **Status:** complete. Live delivery through real e-mail and SMS providers could not be verified from this environment (§9). Three workflow items are re-planned (§9).

## 1. Objectives

Until now HRMaster+ notified people only inside the app. This stage adds:
- **e-mail and SMS delivery** for the notifications every module already creates;
- **per-person preferences**;
- **scheduled reminders**;
- the account e-mails promised since Stage 3: **password reset by e-mail** and **e-mailed invitations**;
- **scheduled reports by e-mail**, left over from Stage 16;
- **approval delegation**, one of the workflow items moved here in the Stage 16 report.

Ghana-specific choices:
- SMS through **Hubtel** or **Arkesel**, two Ghanaian gateways;
- phone numbers normalised from local formats (`024 411 1222` → `233244111222`);
- e-mail through an **HTTPS API (Resend)**, because free Render services have blocked outbound SMTP ports 25, 465 and 587 since September 2025.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/messaging.py`: `MessagingSettings` (per organization), `NotificationPreference` (per user and topic), `OutboundMessage` (the outbox: address, body and attachments encrypted), `ApprovalDelegation`. `ReportSchedule` gains `email_copy` and `attach_excel` |
| Channels | `app/services/channels.py`: e-mail through `resend`, `smtp`, `console`, `memory` (tests) or `none`; SMS through `hubtel`, `arkesel`, `console`, `memory` or `none`. Uses the standard library only (no new dependency); raises `DeliveryError`, which is either permanent or retryable |
| Notifications | `app/services/notifications.py`: `notify()` (same signature as before, plus `category`, `email`, `sms` and `private_body`); topics, preferences, e-mail/SMS composition, queueing, delivery with back-off, purge |
| Reminders | `app/services/reminders.py`: a daily "waiting for your approval" digest |
| Delegation | `app/services/delegation.py`, wired into `leave.approvers_for`/`can_decide`/`can_view`/`decide` and `training.can_decide` |
| Accounts | `app/services/accounts.py`: signed, single-use password-reset tokens; throttling; invitation e-mail |
| Blueprints | `app/blueprints/messaging.py`: `/account/notifications`, delegations, `/app/settings/notifications` (settings, test, delivery log, retry); CLI `flask notifications deliver \| remind \| purge`. `auth`: `/forgot-password` and `/reset-password/<token>` |
| Templates | `app/templates/email/notification.{html,txt}` (table layout with inline styles, which mail clients need), `messaging/*`, `auth/forgot*.html` and `auth/reset*.html` |
| Deployment | `render.yaml`: the notification variables (`sync: false`), a new `hrmaster-mailer` cron job every 5 minutes, and the daily job extended with `remind`, `purge` and `deliver`; `.env.example`; README variables table |

### How a notification travels

1. **A module calls `notify()`.** This is unchanged, so all 63 existing call sites gained e-mail and SMS without being rewritten.
2. **The topic is worked out:** either given explicitly (all approval requests now pass `category="approvals"`), or inferred from the link (`/app/leave…` → leave, `/app/me/cases…` → relations, and so on).
3. **Preferences decide the channels.** Each person's settings are checked against the topic's defaults. Account e-mails cannot be switched off.
4. **The organization's settings are checked:** whether e-mail is on, and whether SMS is on and still under its monthly cap.
5. **E-mail and SMS are queued** in `outbound_messages`, encrypted, with a masked address kept for the log.
6. **`flask notifications deliver`** (every 5 minutes) sends what is due, most urgent first:
   - on PostgreSQL it uses `FOR UPDATE SKIP LOCKED`, so overlapping runs never send twice;
   - retries come after 1, 5, 15, 60 and 240 minutes, after which the message is marked failed;
   - permanent errors (4xx, refused recipient, bad credentials) fail at once;
   - Resend calls carry an `Idempotency-Key`.
7. **Urgent e-mails** (password resets, invitations, test messages) are also tried immediately within the request. If that fails, they stay queued for the cron job.

### Privacy rules (Data Protection Act, 2012, Act 843)

- **Employee-relations updates** are sent as "You have an update on a confidential matter. Sign in to read it". No case number, names or dates.
- **Pay amounts are never e-mailed.**
  - The "payroll ready for approval" message keeps its totals in the app (`private_body`).
  - For the pay topic, the body is never e-mailed.
  - Payslip e-mails link to the app; there is no attachment.
- **The outbox is encrypted:** addresses, bodies and attachments. The delivery log shows masked addresses and subjects only, never bodies. Entries are deleted after 180 days.
- **The password-reset form gives the same answer whether or not an account exists.**
- **A scheduled-report Excel attachment is opt-in per schedule**, with a warning that it contains personal data.

## 3. Features implemented

- **E-mail** to every user, per topic. There are 14 topics; for example "Waiting for my approval", "My leave", "Pay", "Documents & letters" and "Employee relations".
  - Each e-mail is branded with the organization's name and has a one-click button, a plain-text version, and a footer link to "Change what you receive".
- **SMS** (off by default):
  - an administrator turns it on, sets a registered sender ID (up to 11 characters) and a monthly cap;
  - people opt in per topic once they have a mobile number;
  - texts stay within 300 characters and include the link;
  - SMS over the cap are recorded as "skipped".
- **Organization page "E-mail & SMS"** (Administration):
  - figures for sent, queued and failed messages and SMS used this month, and which service is connected;
  - a warning when e-mail only goes to the server log;
  - sender name and reply-to address;
  - an end-to-end **test message**;
  - a **delivery log** with channel and status filters and **Retry**.
- **Personal page "Notification settings":** an in-app / e-mail / SMS grid per topic, laid out for phones too.
- **Forgot password:**
  - a link on the sign-in page;
  - the e-mail is sent immediately;
  - the link expires after 60 minutes and works once, because it is tied to the current password hash;
  - at most 3 requests per hour per account;
  - resetting also clears a lockout, sends a "password changed" security notice and is audited.
- **Invitations are e-mailed** from both Users & roles and an employee's profile. The page says whether the e-mail was sent, queued or failed, and still shows the one-time link to copy for WhatsApp or in-person handover.
- **Scheduled reports by e-mail.** Two new schedule options: "Also e-mail each recipient" (on by default) and "Attach the figures as an Excel file". The recipient's own preference still applies.
- **Daily approval digest** (`flask notifications remind`): at most one a day per approver, listing leave requests, training requests, payroll runs, HR requests and profile changes that have waited more than a day. It goes to delegates too.
- **Approval delegation** under Notification settings → "Away? Delegate your approvals":
  - choose a colleague who can approve, plus the dates;
  - the delegate is notified and the delegation is audited;
  - the delegate sees the requests in their approvals queue and can decide leave and training requests;
  - the approval trail records "decided by Yaw Darko on behalf of Kofi Boateng";
  - overlapping delegations are refused, and only the delegator (or HR) can cancel one;
  - HR-level approval steps are not delegated, because they already go to all of HR.
- **Navigation and roadmap:** "Notification settings" in the Personal section and in the user menu; "E-mail & SMS" under Administration. The dashboard roadmap now shows Stage 18 (Billing) and Stage 19 (PWA).

## 4. Database changes

Migration `9e3cdea999af`:
- **New tables:** `messaging_settings`, `notification_preferences`, `outbound_messages`, `approval_delegations`.
- **New columns:** `report_schedules.email_copy` and `report_schedules.attach_excel`, with server defaults so existing rows are valid.

`outbound_messages.organization_id` is nullable, so platform staff (who have no organization) can receive a password reset. The tenant-isolation guard test lists it next to `users` and `audit_logs`.

Verified on SQLite and PostgreSQL 16: upgrade, `flask db check` ("No new upgrade operations detected"), downgrade, re-upgrade and check again.

## 5. Test results

- **SQLite:** **322 passed** (308 plus 14 new in `tests/test_notifications.py`).
- **PostgreSQL 16:** **322 passed** on the full suite.
- **Lint:** the Stage 17 files pass `ruff --select F821,F811,F632,E9,F401,F841`.

The new tests cover:
1. **Notify → outbox → delivery job:** the subject, absolute link, unsubscribe footer, masked address and "Delivered 1" output.
2. **Preferences:** e-mail off for a topic; in-app off; defaults; account e-mails locked on.
3. **Privacy:** the relations e-mail has no case number or details; the payroll approval e-mail has no amounts, while the in-app copy keeps them.
4. **SMS:** off until the organization opts in; a phone number is required; MSISDN normalisation; sender ID; the monthly cap gives "skipped".
5. **Retries:** back-off timing, failure after the last retry, immediate failure on permanent errors, and Retry from the log.
6. **Password reset:**
   - an unknown address gets the same page and no e-mail;
   - the reset e-mail is sent immediately;
   - weak passwords are rejected;
   - the link is single-use and a bad token gets 400;
   - signing in with the new password works;
   - the security notice is sent and the events are audited.
7. **Reset limits:** throttled to 3 an hour; tokens expire.
8. **Invitation e-mail:** content, link and the status shown on the page.
9. **Organization settings:**
   - only administrators can open them;
   - sender name and reply-to are used;
   - test e-mail and test SMS, including an invalid number;
   - e-mail switched off still sends account e-mails;
   - another organization can neither see the log nor retry a message (404).
10. **HTTP backends** (with `urlopen` mocked):
    - the exact Resend, Hubtel and Arkesel URLs, auth headers and JSON bodies, plus attachments and the idempotency key;
    - a 401 is permanent; a 503 is retried.
11. **Daily digest:** not sent before a day has passed, then sent once, and not repeated the same day.
12. **Delegation:**
    - an employee can't be chosen;
    - before delegating, the deputy can't decide;
    - after it, they are notified, see the request and approve it, with the "on behalf of" note;
    - overlaps are refused, only the delegator can cancel, and after cancelling the deputy can no longer decide.
13. **Scheduled report e-mail** with an Excel attachment that opens.
14. **Sign-in requirements:** the preferences page needs sign-in; "forgot password" redirects signed-in users.

### Browser walkthrough

A Playwright walkthrough with Chrome ran against the production build (Gunicorn, PostgreSQL, production config) with `EMAIL_BACKEND=console` and `SMS_BACKEND=console`, and covered:
- inviting a user;
- the E-mail & SMS settings, with SMS turned on;
- a test SMS and a test e-mail;
- `flask notifications remind` and `deliver` in production mode;
- a manager turning on SMS for approvals and delegating to a colleague, who then approved on his behalf;
- the forgot-password flow end to end, including the used-link page;
- rendering the e-mails as recipients see them, desktop and 390px mobile;
- the delivery log in light and dark mode;
- the mobile preferences and settings pages.

Result: no console errors other than the expected 400 on the used reset link, no failed requests, and **no horizontal overflow**. Screenshots `docs/screenshots/290`–`310`.

Issues found in the walkthrough and fixed:
- **After approving on a manager's behalf, the delegate got a 404** on the request page, because view access ended when the request stopped being pending. Anyone who decided a step can now view the request.
- On phones, the preference grid's SMS column was clipped; the columns are now compact.
- The account-e-mail note and the divider on the settings page were unstyled.

## 6. Acceptance checklist

| Requirement | Status |
|---|---|
| E-mail notifications | ✅ Resend (HTTPS) or SMTP; branded HTML and text; every existing notification |
| SMS alerts | ✅ Hubtel and Arkesel adapters; organization opt-in, sender ID, monthly cap |
| Preferences | ✅ per user × 14 topics × in-app/e-mail/SMS |
| Scheduled reminders | ✅ daily approval digest; Stage 14 document reminders now also e-mailed |
| Reliable delivery | ✅ encrypted outbox, retries with back-off, delivery log, retry, skip-locked, idempotency key |
| Password reset by e-mail | ✅ single-use, 60-minute, throttled, audited |
| Invitations by e-mail | ✅ |
| Scheduled reports by e-mail | ✅ optional Excel attachment |
| Approval delegation | ✅ leave and training |
| RBAC and tenant isolation | ✅ tested |
| Tests | ✅ 14 new, 322 total |

## 7. Decisions taken

1. **Outbox plus cron instead of sending inside requests.** A slow or failing provider never slows down or breaks an approval. Retries survive restarts, and administrators can see what happened. The only exceptions are urgent account e-mails, which are also tried at once.
2. **Every 5 minutes, not every minute.** Render bills cron jobs per running minute; 5 minutes is a reasonable delay for HR notifications. Urgent e-mails don't wait for it.
3. **Resend is the recommended e-mail service** on Render because SMTP ports are blocked on free services. SMTP is still supported for organizations on paid instances or with their own relay.
4. **SMS is opt-in at both levels** (organization and person) and capped, because it costs money per message.
5. **Notification e-mails don't attach payslips.** Sending a payslip as a PDF needs server-side PDF generation and, by good practice, a password-protected file. That belongs with document generation, not notifications (§9). The e-mail says the payslip is ready and links to it.
6. **Delegation covers line-manager steps only** (leave and training). HR steps already go to everyone with HR permissions.
7. **One digest a day, not one reminder per item.** Approvers with several waiting items get one message.

## 8. Security notes

- Reset tokens are signed (itsdangerous with `SECRET_KEY`), tied to a fingerprint of the current password hash (so they are single-use and die when the password changes), and limited to 60 minutes. Requests are rate-limited and audited.
- Provider keys come only from environment variables and are never shown in the UI.
- Outbox rows are encrypted at rest and purged after 180 days. The log masks addresses.
- Delegation can't target oneself or someone without approval rights, can't overlap, and is recorded in the audit log and on every decision.
- E-mail templates are rendered with Jinja autoescaping; user-supplied text in e-mails is escaped.

## 9. Known limitations and next steps

| Item | Where it goes |
|---|---|
| **No live call to Resend, Hubtel or Arkesel was possible from this environment.** The adapters follow the providers' published APIs (Resend `POST /emails` with Bearer auth; Hubtel `POST https://smsc.hubtel.com/v1/messages/send` with Basic auth; Arkesel `POST https://sms.arkesel.com/api/v2/sms/send` with an `api-key` header), and the tests check the exact requests. The first live send should be checked with "Send a test" after deploying the keys | At deployment |
| No delivery receipts or bounce webhooks yet; "sent" means the provider accepted the message | Later, with a webhook endpoint (Stage 20, API) |
| Payslips are not attached to e-mails (PDF generation and password-protected PDFs) | Stage 19 (PWA and documents output) or on request |
| No WhatsApp or push notifications | Push notifications with the PWA in Stage 19; WhatsApp Business is a candidate later |
| Three workflow items from the Stage 13 list are **not** done in this stage: routing HR requests to a department head first, a separate overtime approval step, and turning appraisal recommendations into salary changes. Each needs product decisions, such as which requests route where and how approved salary changes flow into payroll inputs. They are re-planned as a focused **workflow stage after Stage 22**, unless you want them sooner | Stage 23 (workflows), proposed |
| No quiet hours for SMS; texts are sent when the cron job runs | Small addition if requested |
