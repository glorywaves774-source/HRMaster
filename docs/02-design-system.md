# HRMaster+ Design System (Stage 2)

An Apple-inspired, premium enterprise interface: calm neutrals, deep navy brand colour, teal and blue accents, generous whitespace, soft elevation and quick, subtle motion.

**Source files**

| File | Purpose |
|---|---|
| `app/static/css/tokens.css` | Design tokens (colour, type, spacing, radius, shadow, motion, layout) for light and dark themes |
| `app/static/css/app.css` | Component library |
| `app/static/icons/sprite.svg` | 85 vendored [Lucide](https://lucide.dev) icons (ISC licence); no CDN |
| `app/static/js/theme-init.js` | Applies the saved theme before first paint |
| `app/static/js/app.js` | Behaviours (theme, sidebar, drawer, menus, toasts, confirm dialogs, password reveal, copy, auto-submit filters) |
| `app/templates/components/macros.html` | Jinja component macros |
| `app/templates/layouts/` | `base`, `app` (authenticated shell), `auth` |

The app uses no inline JavaScript. All behaviour is wired through `data-*` attributes, so the Content-Security-Policy can use `script-src 'self'`. A test enforces this.

## Tokens

| Group | Tokens |
|---|---|
| Brand | `--navy-900 #0B1F3A` (primary), `--teal-600 #0D9488` / `--teal-500` (accent), `--blue-600 #2563EB` (interactive) |
| Semantic | `--bg`, `--bg-elevated`, `--bg-subtle`, `--border`, `--text`, `--text-muted`, `--primary`, `--accent`, `--link`, `--focus-ring` |
| Status | `--success`, `--warning`, `--danger`, `--info`, `--neutral` (each with a `-bg` tint). Use the same status colours in every module |
| Type | System SF Pro / Inter / Segoe UI stack; scale 12 · 13 · 15 · 17 · 20 · 26 · 34 · 48 px; display tracking −0.02em |
| Spacing | 4-pt grid: `--space-1` (4px) … `--space-20` (80px) |
| Radius | 6 · 10 · 14 · 20 · full |
| Elevation | `--shadow-xs` … `--shadow-lg` |
| Motion | 120 / 200 / 320 ms, `cubic-bezier(.2,.8,.2,1)`; disabled under `prefers-reduced-motion` |

Dark mode overrides only the semantic tokens (`:root[data-theme="dark"]`), so components never need theme-specific code. Users can choose Light, Dark or System from the profile menu, and the choice is remembered per browser.

## Layout & navigation

| Breakpoint | Behaviour |
|---|---|
| Desktop > 1100px | 256px sidebar, collapsible to a 72px icon rail (remembered) |
| Tablet 769–1100px | Sidebar auto-collapses to the icon rail |
| Mobile ≤ 768px | Off-canvas drawer (☰) + bottom tab bar; tables turn into stacked cards (`.table-stack`); stat cards sit two per row |

The top bar holds global search (⌘K / Ctrl-K focuses it), the trial badge, the theme toggle, the notification centre and the profile menu. Breadcrumbs sit at the top of inner pages.

## Components

| Component | Classes / macro |
|---|---|
| Buttons | `.btn` + `-primary`, `-secondary`, `-ghost`, `-accent`, `-danger`, `-danger-soft`; `-sm`, `-lg`, `-icon`, `-block`; automatic loading spinner on submit |
| Forms | `field()`, `password_field()` macros; inline errors with `role=alert`; `.form-grid` (2 columns, 1 on mobile); `.choice` radio cards |
| Cards | `.card`, `.card-header/body/footer`, `.stat-card` |
| Data tables | `.table`, `.table-toolbar` (search + filter selects), `pagination()` macro, `.cell-user` |
| Badges | `badge()`, `status_badge()` — trialing/active/suspended/pending/expired… |
| Feedback | `toasts()` (from flash messages, auto-dismissing), `.alert-*`, `empty_state()`, `.skeleton` loading placeholders, error pages |
| Dialogs | Native `<dialog>` confirmation: add `data-confirm="…"` to any form |
| Menus | `.menu` / `.menu-panel` for profile and notification menus |
| Other | `avatar()`, `brand_mark()` (tenant logo / colour), `.tabs`, `.kv` lists, `.checklist`, `.progress` |

## Role-specific interfaces

Every role uses the same shell. Navigation and dashboard content come from the user's permissions, so a new module only adds a nav item and permission keys.

| Interface | What it shows (Stage 3) | Grows into |
|---|---|---|
| Platform administrator | Platform console: tenant KPIs, organizations, suspension, platform audit | Billing, revenue, consent-based support (Stage 21) |
| Organization administrator | Full workspace: KPIs, setup checklist, activity, users & roles, settings, branding, audit | All modules |
| HR manager / HR officer | Dashboard, users (view/invite), audit (manager) | Employees, attendance, leave, recruitment… |
| Finance officer | Dashboard | Payroll, statutory reports |
| Department head / Supervisor | Dashboard | Team attendance, approvals, appraisals |
| Auditor | Dashboard, users (read), audit log | Reports (read-only) |
| Employee | Self-service hub, notifications, account | Payslips, leave, attendance, documents (Stage 9) |

## Accessibility

- WCAG AA contrast for text tokens in both themes
- Visible focus ring on every interactive element; skip link
- Icons are `aria-hidden`; icon-only buttons have `aria-label`
- Form errors are announced; native `<dialog>` handles focus trapping
