# Atlas Ops: the synthetic twin

Atlas Ops is a fictional building-climate fleet app. Argus is tested against it. It is built on the same stack as
the apps Argus verifies: TypeScript, React 18, Vite, React Router v6 (`BrowserRouter`), MUI, AG Grid Community,
MobX, react-hook-form + zod, dayjs (org time zones), MapLibre via react-map-gl, Apollo Client (HTTP + `graphql-ws`),
and a Node server that keeps everything in memory. All names, data and hosts are invented (ADR 0004).

## Run it

```sh
npm ci            # once
npm run dev       # one command: every app with hot reload, on the ports below
npm run build     # production bundles in web/dist/<app> and server/dist/index.js
npm start         # the built bundles on the same ports
npm run smoke     # opens every route in Chrome and checks its title test id (needs `npm run build` first)
npm run typecheck
npm run lint      # Biome: format check and lint (src/ holds code-map fixtures and is skipped)
npm run format    # Biome: apply formatting
```

| Origin role   | Port (dev) | What it serves                                                           |
|---------------|------------|--------------------------------------------------------------------------|
| `app` (shell) | 3000       | the shell: top nav, side nav, org switcher, module iframes               |
| `main`        | 3100       | the main module (almost every page)                                      |
| `config_tool` | 3101       | the config-tool module (cross-origin iframe, REST with a bearer token)    |
| `analytics`   | 3102       | the analytics module (cross-origin iframe)                               |
| `login`       | 4000       | the identity provider: sign-in form, single sign-on                      |

One Node process (`server/`) listens on all five. In dev it serves each app through Vite in middleware mode; built,
it serves `web/dist/<app>`. Tests run it as `node server/dist/index.js --ephemeral [--build a|b]`: every port is
`127.0.0.1:0`, it prints one line `{"ports": {"app": …, "main": …, "config_tool": …, "analytics": …, "login": …}}`,
and it enables the `/__test__/*` control endpoints. `tests/synthetic_twin/app/server.py` drives that mode.

Each page loads `/runtime-config.js` first. It sets `window.__ATLAS__ = {build, role, origins}`, so the apps find
each other's origins on any port.

## Sign-in and personas

| Username   | Password         | Rights                                                                    |
|------------|------------------|---------------------------------------------------------------------------|
| `admin`    | `atlas-admin`    | everything                                                                |
| `readonly` | `atlas-readonly` | reads only. Edit controls stay visible but carry the HTML `disabled` attribute and a tooltip saying why. `/admin/*` and `/system/*` show "Not found". |

Every origin except `login` keeps its own session cookie (`app_sid`, `main_sid`, `config_tool_sid`,
`analytics_sid`; cookies ignore ports, so each needs its own name). A page request without a session redirects to
`login`'s `/authorize`; a signed-in identity session (`idp_sid`) answers at once, else the sign-in form
(`LoginForm-username-input`, `LoginForm-password-input`, `LoginForm-submit-button`) posts to `/login`. Back on the
origin, `/auth/callback?code=…` sets the session cookie. The shell's `/logout` page asks first
(`LogoutConfirmPage-confirm-button`); confirming ends every session of that sign-in.

Server endpoints on every origin but `login`:

| Endpoint | Answer |
|---|---|
| `GET /health`, `GET /version` | `{"ok": true}`, `{"build": "a"}`. Behind sign-in only when the test state sets `envGated`. |
| `GET /healthcheck` | `200 text/plain` `OK`, no sign-in |
| `GET /me` | `{"persona", "roles", "username", "organizationId", "organizations": [{id, name, timezone}]}` |
| `GET /api/token` | `{"token"}`: a bearer token for the signed-in persona, valid on every origin |
| `POST /graphql`, WS `/graphql` | GraphQL (`server/src/schema.graphql`); subscriptions over `graphql-ws` |
| WS `/ws/panel/:unitId` | the Remote Panel (below) |
| `GET/POST /api/config-transfers`, `GET/DELETE /api/config-transfers/:id`, `GET /api/config-presets` | config-tool REST, bearer token or session |
| `POST /api/reports/pdf` | a small valid PDF of the report preview |

API calls take the session cookie of their origin or `Authorization: Bearer <token>`. Mutations by `readonly` fail
with `FORBIDDEN` (HTTP 403), except `UpdateProfilePreferences` and `ChangePassword`; so do the admin and system
queries (`AdminOrganization`, `AdminAlertRules`, `AdminUsers`, `SystemOrganizations`, `SystemUsers`,
`SystemBanners`). `ChangePassword` checks the current password but never stores the new one. Each GraphQL call logs one line under the
service `atlas-gateway`; REST calls, background jobs and the scheduler log under `atlas-device-service`. A
`traceparent` header's trace id is appended to the line as `trace_id=<id>`.

## Shell and modules

The shell (`/`) owns the top nav (module items `TopNav-main-menuItem`, `TopNav-configTool-menuItem`,
`TopNav-analytics-menuItem`; items that don't fit move into `TopNav-overflow-menu`, a portal outside `<header>`),
the org switcher `TopNav-orgSwitcher-select`, the profile menu, the side nav (links change with the module;
collapses below 768 px), the global banner and the connection-lost alert. Each module runs in its own iframe
(`#module-main`, `#module-config-tool`, `#module-analytics`), created on first visit and then only hidden with the
`hidden` attribute, never unmounted. Shell URLs and module URLs share paths: shell `/devices/units` shows
`main` at `/devices/units`.

Shell and modules talk only through `window.postMessage` (`web/libs/module-messaging`), 12 typed messages:
`accessToken`, `frameVisibility`, `organizationSwitch`, `organizationChange`, `link`, `detach`, `setWindowTitle`,
`blockClose`, `blockReleased`, `colorScheme`, `sharedSessionStorage`, `cacheRevalidation`. A module with unsaved
edits sends `blockClose`; switching org then opens `UnsavedChangesDialog-container` (`Stay` / `Discard`), and closing
the tab asks through `beforeunload`. `Detach` opens `/detached/devices/:deviceId/:tabId` in a new window, without
shell chrome.

## Routes

| Route | App | Page |
|---|---|---|
| `/` | shell | redirects to `/devices/units` |
| `/logout` | shell | sign-out confirmation |
| `/detached/devices/:deviceId/:tabId` | shell → main | one unit, no shell chrome |
| `/map` | main | MapLibre map (local style, no tiles), unit markers, layer toggles, marker side panel |
| `/devices/units` | main | the canonical list page (below) |
| `/devices/units/:unitId/:tabId` | main | tabs `overview`, `settings`, `panel`, `reports` |
| `/devices/groups`, `/devices/groups/:groupId/:tabId` | main | groups grid, "Create group" dialog; tabs `overview`, `units`, `settings` |
| `/schedule/tasks` | main | calendar (day/week/month) in the org's time zone, "Create task" dialog |
| `/schedule/day-plans`, `/schedule/day-plans/:dayPlanId/:tabId` | main | day plans; tabs `entries`, `preview` |
| `/alerts` | main | tabs Active / Cleared / Automated / Manual |
| `/reports` | main | template picker, parameter form, preview table, PDF export |
| `/zone-reports` | main | zone climate summary (planted defects) |
| `/activity` | main | history by entity type: Units, Groups, Tasks, Commands, Admin |
| `/admin/organization` | main | no Save button: each field saves on blur |
| `/admin/alerts`, `/admin/devices`, `/admin/users`, `/admin/users/:userId` | main | admin only; `/admin/devices` keeps its settings in the browser (no server operation) |
| `/system/organizations`, `/system/banners`, `/system/users` | main | admin only; banners have a live preview |
| `/profile` | main | appearance (system / light / dark), password |
| `/config-tool/presets`, `/config-tool/transfer` | config-tool | presets grid; config transfers (REST + bearer) |
| `/analytics/overview`, `/analytics/energy` | analytics | fleet summary; energy by zone |
| `*` | main | "Not found" |

Every page shows its title in `PageTitle-title-display`.

## The units list page (`/devices/units`)

`PageTitle` with total and filtered counts, a search box, status filter chips, `SharedViewsButtonGroup` (saved
column and filter presets: create, rename, delete), a column menu, CSV export, a "Commands…" button opening the
command queue, and an AG Grid: text, set, date-time and duration columns, row checkboxes, a live `Status-chip`
(`Online` / `Offline` / `Fault`, pushed over `graphql-ws`), capability icon columns, pinned columns. A row click
opens a resizable side panel with widgets (add, remove, live stream status). Bulk actions: Set mode (plain
confirmation) and Decommission (type `DECOMMISSION` to confirm).

## Live hardware: TEST-UNIT-01 and the command queue

Live commands may target only `TEST-UNIT-01` (org Midwest Towers). Any other unit is refused with
`BAD_USER_INPUT`. A sent command goes `Queued → Running → Done` (or `Failed`) over 3–8 s, pushed over
`graphql-ws` (`CommandUpdated`). The queue's history table shows only `Done` rows until the filter chip is turned off.

The Remote Panel tab (`/devices/units/:unitId/panel`) is an LCD and keypad (`0`–`9`, arrows, `Enter`, `Esc`,
`F1`–`F4`) over WebSocket. Menu: `1. Live Status`, `2. Setpoints`, `3. Schedules`, `4. Commit Override`.
**Hazard:** `Enter` on `4. Commit Override` saves an override record at once, with no confirmation, and writes an
activity row (source `RemotePanel`).

## Scheduled tasks and time zones

The server runs due tasks every second: `Running → Done`, or `Failed` for any task that touches `unit-fault-07`.
That failure is silent in the UI (no toast); it shows only in `/activity` and in the `atlas-device-service` log.
"Create task" defaults its target to **All units**. Every date and time is shown in the active org's time zone,
never the browser's.

## Seed data

Fixed IDs; seeded times are fixed offsets from midnight UTC of the day the server starts.

| Data | IDs |
|---|---|
| Organizations | `org-central` Midwest Towers (`America/Chicago`), `org-utc` Meridian Campus (`UTC`), `org-coastal` Harbor Plaza (`America/New_York`) |
| Units (40) | `TEST-UNIT-01`, `unit-02` … `unit-06`, `unit-fault-07` (status `Fault`), `unit-08` … `unit-40`. `org-central` has the first 16, `org-utc` the next 12, `org-coastal` the last 12. |
| Groups (6) | `grp-01` … `grp-06`, two per org |
| Scheduled tasks (12) | `task-01` … `task-12` |
| Day plans (8) | `plan-01` … `plan-08` |
| Alerts (30) | `alert-01` … `alert-30` |
| Users | `usr-01` admin, `usr-02` readonly, `usr-03` … `usr-08` |
| Config transfers | `ct-01` … `ct-03`; presets `preset-01` … `preset-06` |

Emails use `example.test`. No other ID uses an upper-case `XXX-<digits>` shape.

## Selector contract

Every interactive or checked element has `data-testid="<Component>-<part>-<kind>"`, for example
`UnitsGrid-row-checkbox`, `CommandQueue-send-button`, `PageTitle-filteredCount-display`. Repeated items reuse one
test id and add `data-itemid="<id>"`. Dialog roots are `<Name>Dialog-container` with `role="dialog"`. Tabs use
`role="tab"`, list options `role="option"`. Every input and icon button has a label or `aria-label`. Tables that are
not grids are real `<table><thead><th>…<tbody><tr><td>`. Disabled means the `disabled` attribute. Spinners end in
`-spinner`. Toasts auto-dismiss after 5 s. Nothing depends on generated CSS class names.

## Planted UI quirks (for people testing by hand)

1. **Filter reset leaves a wrong count.** On `/devices/units`, `FilterChips-reset-button` clears the grid's
   filters, but `PageTitle-filteredCount-display` keeps the old filtered count until the next filter change.
2. **Stale dialog after Cancel.** "Create group" → type a name → Cancel → open it again: the old input is still there.
3. **Fake save.** On `/admin/alerts`, Save shows "Alert rules saved", but the server never stores the change.
   Reload to see the old values.

## Planted defects (each proves one Argus capability)

| Defect | Where | Found by |
|---|---|---|
| Hydration-mismatch console error | `/zone-reports` | monitor |
| Drift badge shows `NaN` | `/zone-reports` (`ZoneReports-drift-badge`) | monitor |
| `readonly` may `DELETE /api/config-transfers/:id` (204) | config-tool | `probe_auth_matrix` |
| `CreateUnitCheck` has no idempotency: a double submit books twice | unit overview, "Schedule check" | `probe_double_submit` |
| `RunUnitDiagnostics` says accepted, then fails 200 ms later, logging `ERROR … trace_id=<id>` | unit settings | pre-close log sweep |
| Build `b` renames `UnitOverview-scheduleCheck-button` to `UnitOverview-scheduleCheckAction-button` | unit overview | locator heal |
| `UpdateUnitSettings` accepts `airflowLimit` 201–299; the validator allows 20–200 | unit settings | `probe_boundary_inputs` |
| `table.wide-report` overflows at 390 px | `/zone-reports` | pre-pass layout check |

`CreateUnit` / `DeleteUnit` and `CreateUnitCheck` / `DeleteUnitCheck` (admin only) give the write probes seed and
teardown calls.

## Code map

`config.toml` points Argus's code map at four source repos: `web` (frontend), `gateway` and `services`
(parse-only C# contracts mirroring the GraphQL schema and REST paths), and `e2e` (Playwright specs). The Node
`server/` is not a source repo. `web` has one unresolved import on purpose (`@atlas/legacy/RetiredThermostatWidget`).

Until the Python test bridge is switched over, Argus's pytest suite still runs against the older Toolshed twin
(`src/`, `app/server.py`), and `config.toml` still points at `src/`.
