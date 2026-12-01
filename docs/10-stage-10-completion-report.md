# Stage 10 Completion Report: Recruitment

**Release:** `v0.10.0` · **Date:** 23 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Specification module M9:
- vacancies;
- a public job page;
- applications with CVs;
- pipeline stages;
- interviews and scoring;
- offers;
- **converting a candidate into an employee without re-keying.**

Business and Enterprise plans, as set out in the plan table.

## 2. Technical explanation

- **Vacancies** (`Vacancy`):
  - **Details:** linked to a position and department from the structure, with employment type, location, number of openings, description and requirements, an optional salary range (shown publicly only if chosen) and a closing date.
  - **Listing:** public or internal-only, with a hiring manager and scoring criteria (5 defaults, editable).
  - **Identifiers:** a reference (`VAC/2026/0001`) and a URL slug, both unique per organization.
  - **Lifecycle:** draft → open → closed / filled / cancelled. A vacancy is marked filled automatically when hires reach the number of openings.
  - **Establishment warning:** if hiring would put the position over its approved establishment (Stage 5), a warning is shown but hiring is not blocked.
- **Public careers site** (`/careers/<organization>/`):
  - A branded, mobile-first job list, job pages and an application form.
  - **Tenant safety:** the organization is resolved from the URL in the blueprint's own `before_request`, which runs after the app-wide tenant hook. A visitor signed in to a different organization therefore still sees, and applies to, the right one; a test covers this.
  - **Availability:** suspended organizations and plans without recruitment return 404.
- **Applications:**
  - **CV:** a PDF or Word file, checked by content (Stage 4 storage rules).
  - **Consent and minimal data (Data Protection Act, 2012, Act 843):** the form needs explicit consent, which is recorded with a timestamp, and asks only for what is needed (no Ghana Card, date of birth or salary history).
  - **Spam and abuse protection:**
    - a honeypot field;
    - at most 10 applications per hour from one network, using an HMAC of the IP address (the raw IP is never stored);
    - one application per person per vacancy.
  - **Candidate records:** a candidate (unique e-mail per organization) can apply to several vacancies.
  - **Walk-ins, referrals and agency candidates** are added by HR.
  - **Notifications:** recruiters and the hiring manager are notified of new applications.
- **Pipeline:**
  - **Stages:** Applied → Screening → Interview → Offer → Hired, plus Not successful (with a required reason) and Withdrawn.
  - **Views:** a board and a list.
  - **History:** every move and note goes into the application timeline and the audit log.
  - Hired is reached only through conversion; an issued offer must be withdrawn before the candidate can be rejected.
- **Interviews and scoring:**
  - **Scheduling:** in the organization's time zone, with a panel of any users in the organization. Scheduling moves the candidate to Interview and notifies the panel.
  - **Scoring:** each panelist rates every criterion from 1 to 5 and gives a recommendation and comments.
  - **Independent scoring:** a panelist sees colleagues' scores only after submitting their own, which reduces anchoring bias.
  - An interview is completed only when the **whole panel** has scored.
  - **Scorecard:** average, recommendations and per-criterion bars.
  - **"My interviews":** a page with a badge in the menu showing interviews waiting for your score.
- **Offers:**
  1. **Draft:** position, department, type, start date, salary (**encrypted**), probation, a respond-by date, other terms and the signatory.
  2. **Preview:** a watermarked letter.
  3. **Issue:** a reference (`OFF/2026/0001`) and a frozen, encrypted letter snapshot, plus a **secure one-time link** for the candidate:
     - only a SHA-256 hash of the token is stored;
     - the link is shown once;
     - a new link can be generated, which invalidates the old one;
     - responses are served with `Referrer-Policy: no-referrer`.
  4. **Response:** the candidate reads, prints and accepts or declines online, with no account. HR can also record a response given by phone or in writing.
  5. **Afterwards:**
     - offers expire automatically after the respond-by date;
     - a withdrawn or expired offer can be replaced, and **offer references are never reused** (checked against the audit log);
     - a decline closes the application as Withdrawn.
- **Hire:** one click turns an accepted offer into an employee record via the Stage 4 service.
  - **Copied from the candidate:** name, e-mail, phone.
  - **Copied from the offer:** position, department, employment type, start date as hire date, salary, and probation status with its end date.
  - **Other records:** a "hire" movement is recorded and the CV is copied into the employee's documents.
  - **Permission:** requires `employees.manage`.
- **Candidates and data protection:**
  - **Talent pool:** search across every vacancy.
  - **"Delete personal data":** removes name, contact details, CV files, cover letters, timeline notes, interview comments and offer letters, while keeping the statistics. Hired candidates are kept as employee records instead.
- **Access:**

  | Who | Can see |
  |---|---|
  | `recruitment.manage` (Org Admin, HR Manager) | Everything |
  | Hiring manager | Their vacancy and its applicants |
  | Panelists | The interviews they are on and that candidate's application and CV |
  | Other employees | Nothing |

  Every table is tenant-scoped, and a test checks that another organization gets a 404 on every URL.

## 3. Features implemented

| Requirement (M9) | Delivered |
|---|---|
| Vacancies | Linked to structure, establishment check, public/internal, salary range, closing date, hiring manager, criteria |
| Public job page | Careers site per organization with logo, mobile-first, Act 843 notice |
| Applications & CVs | Online form with consent, CV check, duplicate/spam/rate protection; manual entry |
| Pipeline stages | Board + list, reasons, notes, timeline, notifications |
| Interviews | Panel scheduling, local time zone, cancellations |
| Scoring | Criteria × 1–5, recommendations, independent scoring, summary |
| Offers | Draft → preview → issue (reference, frozen letter) → online accept/decline, recorded responses, withdraw, re-offer, expiry |
| Convert → employee | One click, no re-keying, CV filed, vacancy auto-filled |
| Data protection | Consent, minimal data, anonymisation |

Screenshots: `docs/screenshots/130-recruitment-empty.png` to `147-candidates.png`.

## 4. Database changes

Migration `72d73d725692` adds:
- `vacancies` (unique reference and slug per organization)
- `candidates` (unique e-mail per organization)
- `applications` (unique per vacancy and candidate)
- `application_events`
- `interviews`
- `interview_panelists`
- `interview_scores` (unique per interview and user)
- `offers` (unique per application; reference unique per organization)

Verified up/down and `flask db check` on SQLite and PostgreSQL.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–9 | 210 | ✅ | ✅ |
| Stage 10 (`tests/test_recruitment.py`) | 11 | ✅ | ✅ |
| **Total** | **221** | **221 passed** | **221 passed** — 90% coverage |

The Stage 10 tests cover:
- **Access:** the plan gate; permissions and tenant isolation; the hiring manager's view.
- **Careers site:** visibility (draft, internal, closed); a visitor signed in to another organization applying to the right one.
- **Public application:** consent, honeypot, disguised files, file type, duplicates, notifications, audit; the rate limit.
- **Pipeline:** stages, independent scoring, panel completion.
- **Offers:** offer → online acceptance → hire (salary encrypted, token hashed, single use, wrong-organization link rejected, employee fields, CV copied, vacancy filled); decline, new link, withdraw, re-offer with a fresh reference, recorded acceptance, expiry.
- **Data protection:** anonymisation.
- **Pages:** every page renders; the establishment warning.

**Browser check (production mode on PostgreSQL):**
- HR created and published a vacancy.
- Four candidates applied: one on a 390 px phone, three on desktop.
- HR screened them, rejected one with a reason, and scheduled two panel interviews.
- The hiring manager and HR scored independently.
- HR issued an offer; the candidate accepted it on the phone via the link; HR converted them into an employee.
- **No console errors and no 4xx/5xx responses.**

**Found and fixed during testing:**
- **Interviews disappearing:** once the first panelist scored, the interview was marked completed and vanished from the other panelists' lists before they had scored. It now completes only when the whole panel has scored, and "My interviews" is ordered by date and by whether you have scored.
- **Reused references:** a re-issued offer reused the reference number of the withdrawn one. References are now never reused.
- **Copy button:** the careers link's copy button was wired wrongly and would have thrown a script error.
- **Stage selector:** "Move candidate" defaulted to moving backwards; it now defaults to the next stage.
- **Tenant context:** the careers tenant was first resolved in a hook that runs before the app-wide tenant reset, so a visitor signed in to another organization would have been switched back to their own. It is now resolved after the reset.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Candidate → employee without re-keying | `test_offer_accept_online_and_hire` |
| Public applications are safe | Consent, honeypot, file sniffing, rate limit, isolation tests |
| Fair, auditable selection | Independent scoring, required rejection reasons, timeline + audit log |
| Offers are secure and reproducible | Hashed one-time token, frozen letter, never-reused references |
| Tenant-isolated | Isolation tests, including signed-in cross-tenant careers visits |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| No e-mail to candidates (acknowledgement, interview invitations, rejections, offer link): HR sends the offer link via "Open in email" | Stage 17 (notifications/e-mail) |
| No calendar invites (ICS) or video-meeting integration | Stage 17 |
| No screening questions or knockout criteria on the form | On request |
| No drag-and-drop on the board (moves are made from the application page) | UI polish |
| No job-board posting integrations (LinkedIn, Jobberman) | Integration stage |
| Candidates aren't deleted automatically after the 12-month retention period stated on the form; HR anonymises manually | Stage 16 (scheduled jobs) |
| Offer letters are fixed templates printed from the browser | Stage 17 (documents) |

## 8. Decisions taken

1. **The offer link instead of candidate accounts:** candidates shouldn't need a password to accept a job; the one-time hashed link is equally secure for this purpose.
2. **Independent scoring:** a panelist sees colleagues' scores only after submitting their own, which reduces bias.
3. **Establishment is a warning, not a block:** organizations sometimes approve hires above establishment; the warning makes it visible.
4. **IP addresses hashed, not stored:** abuse protection without keeping personal data.

## 9. Next stage: Stage 11, Performance management

Appraisal cycles and templates, goals/KPIs, self-assessment, manager review with calibration, ratings, development plans and performance history on the employee record.
