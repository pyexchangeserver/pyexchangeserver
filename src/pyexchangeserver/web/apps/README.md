# The apps: who owns what

One package per app under `web/apps/`. Three lanes work in parallel and never touch the same file:

| Lane | Apps | Owns |
|---|---|---|
| Mail | `mail` | `apps/mail/`, `static/css/mail.css`, `static/js/mail.js` (+ `compose.js`), `web/dev/mail.py` |
| Calendar | `calendar` | `apps/calendar/`, `static/css/calendar.css`, `static/js/calendar.js`, `web/dev/calendar.py` |
| Contacts + Reminders + Notes | `contacts`, `reminders`, `notes` | each app's `apps/<app>/`, `css/<app>.css`, `js/<app>.js`, `web/dev/<app>.py` |

**Shared, not owned by a lane** (change only through the orchestrator): `web/core/` (app, security,
sessions, `live.py`, `panes.py`, `dbwork.py`, `components/`), `static/css/tokens.css`,
`static/css/shell.css`, `static/css/grid.css`, `static/js/app.js`, `components.js`, `live.js`,
`web/apps/__init__.py` (the registry), `apps/context.py`, `apps/launcher.py`, `apps/settings/`. A lane that
needs a shared component changes goes to the orchestrator; it does not edit them.
`tests/web/test_apps.py` fails when one app imports another.

**The admin** (`apps/admin/`) is not one of the five apps: it has no tile and no `/live` stream,
its pages sit behind `admin/gate.py` (a middleware for every path under `/admin`), and a panel is a
route plus a `Panel` in `admin/views.py` (`PANELS`; `routes.py` gives a panel without a handler the
"not built yet" page). Its pages go through `admin/pages.py:admin_page`, a state-changing handler
wears `@sensitive`, and its CSP forbids inline styles entirely. `static/css/admin.css` and
`static/js/admin.js` are loaded on its pages only; `web/dev/admin.py` makes the first dev user admin.

## What each app package has

```
apps/<app>/routes.py   routes(context) -> list[web.RouteDef]   the aiohttp handlers
apps/<app>/views.py    htpy pages and components
apps/<app>/model.py    the typed layer over the store (its docstring is the write table)
static/css/<app>.css   loaded on this app's pages ONLY (after tokens.css and shell.css)
static/js/<app>.js     loaded on this app's pages ONLY (after htmx, app.js, components.js, live.js)
web/dev/<app>.py       seed(session, mailbox, *, address, peer): fixtures for the dev instance
```

## How to add things

- **A route.** Add it to `routes()` in your `apps/<app>/routes.py`. Nothing else registers it:
  `web/apps/__init__.py` calls every app's `routes(context)` once, from a fixed list
  (`ROUTE_BUILDERS`). `context` is an `AppContext` (`dbwork`, `bus`, `config`, `rspamd`).
- **Page vs fragment.** Return `render_page(request, Page(title=..., content=..., app=APP))`: a full
  document for a normal request, only the content (plus `<title>`) for an htmx request. Pass
  `styles=`/`scripts=` for *extra* files; your own `css/<app>.css` and `js/<app>.js` are loaded by
  `document()` because `app=APP` is set.
- **CSS / JS.** Put them in your own two files. No `style=` attribute and no inline script or `on*=`
  in any view (`tests/web/helpers.assert_clean_markup`); use classes. Use the tokens (`var(--accent)`,
  `var(--bg-selected)`, ...) so light and dark both work.
- **Seed data.** Fill in `web/dev/<app>.py`; `scripts/web_dev_instance.py` calls it once per seeded
  user (through `store.service` and the shared modules, never raw SQL).
- **Live panes.** Wrap a pane that shows mailbox data in `live_pane(...)`
  (`web/core/components/live.py`), read its watermark (`store.current_watermark`) in the SAME
  `dbwork.read` as its data, and start its handler with
  `unchanged_response(request, dbwork, mailbox_id, folder_fids=[...])` (`web/core/panes.py`): it
  answers `204` when nothing in those folders changed since the watermark the pane was rendered at.
  Mark an open form or editor `data-live-editing`: a pane containing one is never re-rendered. Its
  "changed elsewhere" bar is shown only if the item the editor edits changed, so give the editor
  `data-live-check`: a URL of yours that answers `version_check_response(current, held)`
  (`web/core/panes.py`: `204` still the change number the form holds, else `200` with the body
  `changed` or `gone`, never a 4xx the browser would log; read inside the session's own mailbox), or `NOTHING_TO_CHECK` for the form of a new item. An
  editor without it gets the bar on any change of the mailbox.

## Shared components (`web/core/components/`)

`shell` (document, top bar, apps popover, account menu, launcher), `layout` (`three_pane`,
`empty_state`), `menu` (`popover_menu`, `menu_item`: destructive items red and last), `sheet`
(`settings_sheet`: the two-column settings modal), `segmented` (`segmented_control`), `dialog`
(`confirm_dialog`), `live` (`live_pane`, `changed_elsewhere_notice`), `icons` (`icon`, from the Lucide
sprite). Class names for sidebar rows (`.sidebar-item`), list rows (`.list-row`), toolbars
(`.pane-toolbar`, `.search-field`) are in `shell.css`; the seven calendar colours are `.cal-red` ...
`.cal-brown` (`grid.css`, values in `tokens.css`).

## Preferences and time zone

- **Store.** `web/core/prefs.py` over the `web_pref` table: `get_prefs(session, user_id, prefix)`,
  `get_pref(session, user_id, key, default)`, `set_pref(...)` (upsert; key at most 64 characters,
  value 4096; `ValueError` otherwise), `delete_pref(...)`. Call them through `dbwork.read/write` like
  any store function. Keys are namespaced by app (`"mail."`, `"calendar."`, `"contacts."`,
  `"reminders."`, `"notes."`); the shared keys are `timezone` (IANA name), `week_start` (`0` Sunday
  ... `6`) and `clock` (`"12"` or `"24"`), validated on write and defaulted on read.
- **In a handler: no database call.** The session gate reads the shared keys together with the
  session, so `request_prefs(request)` (`web/core/sessions.py`; a `SharedPrefs` of `timezone`,
  `clock`, `week_start`) and `request_zone(request)` (a `ZoneInfo`, Europe/London until the user has
  one) are plain function calls. Inside a store function that already has a `session`, use
  `user_zone(session, user_id)` or `shared_prefs(session, user_id)`.
- **How the zone is learned.** Every signed-in page carries `<meta name="user-timezone">` (the stored
  name, empty when there is none). When it is empty, `app.js` posts the browser's
  `Intl.DateTimeFormat().resolvedOptions().timeZone` once to `POST /prefs/timezone`
  (`timezone=<IANA name>`; CSRF header like every POST; `204`, or `422` for an unknown name). A
  Settings control that changes the zone calls `set_pref(..., "timezone", name)`; it takes effect
  on the next request.
- **Formatting.** Use `web/core/dates.py` and never `strftime`/`isoformat` for what the user sees:
  `list_date(when, zone, clock=..., now=...)` (today `3:33 PM`, `Yesterday`, a weekday name for the
  last six days, else `13/10/2026` in a `Europe/` zone and `10/13/2026` elsewhere),
  `long_date` (`Oct 13, 2026 at 3:33 PM`), `clock_time`, `short_date`. All take UTC datetimes
  (naive ones count as UTC) and convert through the user's zone, so daylight saving never moves a
  time to the wrong day.
