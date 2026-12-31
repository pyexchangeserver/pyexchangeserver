# Working on the web apps

For a change to one screen, start with its route. The route gets data from the model and
passes it to a Python view. The view uses htpy to produce HTML. An htmx request can replace
part of the page without reloading the rest.

| What you want to change | Where to start |
|---|---|
| The top bar, app switcher, account menu or launcher | [Shared shell](../core/components/shell.py) and [launcher route](launcher.py) |
| Date and time, sign-in, app passwords, browsers or links to app settings | [Settings](settings/) |
| Mail, composer, rules or scheduled messages | [Mail](mail/), [mail.js](../static/js/mail.js) and [compose.js](../static/js/compose.js) |
| Events and invitations | [Calendar](calendar/) |
| Names, lists and notes | [Contacts](contacts/), [Reminders](reminders/), [Notes](notes/) |
| Server administration | [Admin](admin/) and its [access checks](admin/gate.py) |
| Shared colours, spacing or layout | [tokens.css](../static/css/tokens.css), [shell.css](../static/css/shell.css), [grid.css](../static/css/grid.css) |

## Try a change locally

Start at the repository root. The [development server](../../../../scripts/web_dev_instance.py)
uses a temporary database, two test accounts and a local mail sink. It prints the sign-in
details for this run. Open `http://127.0.0.1:18444` locally, then press Ctrl-C in the terminal
to stop it.

```bash
uv sync --locked
uv run python scripts/web_dev_instance.py
```

Each app has a [seed module](../dev/) that runs once per test user. Use the shared store
services to create examples. The first user gets admin access. To check the shared page
and settings behaviour, run these tests in another terminal.

```bash
uv run pytest tests/web/test_apps.py tests/web/test_shell.py tests/web/test_prefs.py
```

## Add a page

1. Register the handler in the app's `routes.py`. The [registry](__init__.py) already calls
   each builder in `ROUTE_BUILDERS` once. [AppContext](context.py) provides `dbwork`, `bus`,
   `config` and `rspamd`.
2. Put database work in `model.py` and use `dbwork.read` or `dbwork.write` from the handler.
   Keep rendering in `views.py`. If multiple apps need the same code, use a shared module.
   [Import checks](../../../../tests/web/test_apps.py) keep one app from importing another.
3. Return `render_page(request, Page(title=title, content=content, app=APP))`. The
   [renderer](../core/render.py) sends a document on a direct visit and the content plus
   `<title>` for an htmx request. Verify both paths, including validation errors. The
   browser's Back replaces what is in `<main>`. Put what has to stay, such as the mail being
   written, beside it with `Page(beside=...)`.
4. `app=APP` loads the matching stylesheet and script on this app's pages. Use `styles=`
   and `scripts=` for additional files. Keep scripts, event handlers and styles out of
   inline markup. See `assert_clean_markup` in [the test helpers](../../../../tests/web/helpers.py).

### Reuse the shared components

The [components](../core/components/) provide `three_pane` and `empty_state` for layout,
`popover_menu` and `menu_item` for actions, `settings_sheet` for preferences,
`segmented_control` for related choices, `confirm_dialog` for confirmation and `icon` for
the Lucide sprite. Put destructive actions last and mark them as destructive.

Use `.sidebar-item`, `.list-row`, `.pane-toolbar` and `.search-field` for familiar controls.
Colour tokens such as `var(--accent)` and `var(--bg-selected)` work across themes. Calendar
colours run from `.cal-red` to `.cal-brown`. Test with a narrow window, keyboard navigation,
light and dark themes and reduced motion. Put optional animation behind
`prefers-reduced-motion: no-preference`. Give clear feedback even when nothing moves.

## Put a preference where people can find it

The top bar links to **Settings** from every app. Use **Your account** for choices that
follow the person between web apps, such as time zone and security. For a choice like
signature or default calendar, keep the control in its app and link to it from
[App settings](settings/views.py). Reminders lists and Notes folders are managed in the
apps themselves. Phone and Mac display preferences remain local to those devices.

[Preferences](../core/prefs.py) live in `web_pref`. Call `get_prefs`, `get_pref`,
`set_pref` and `delete_pref` through `dbwork`. Use app prefixes such as `mail.` or
`contacts.`. `set_pref` inserts or updates and raises `ValueError` for keys over 64
characters or values over 4,096.

| Shared key | Stored value |
|---|---|
| `timezone` | IANA name such as `Europe/London` |
| `week_start` | `0` for Sunday through `6` for Saturday |
| `clock` | `"12"` or `"24"` |

The [session gate](../core/sessions.py) loads these values with the session. Handlers can
call `request_prefs(request)` and `request_zone(request)` without another query. In store
code with an existing session, use `shared_prefs(session, user_id)` or `user_zone(session, user_id)`.

Before the first choice, the time zone falls back to Europe/London. If the `user-timezone`
meta value is empty, [app.js](../static/js/app.js) sends the browser's IANA zone to
`POST /prefs/timezone` with the CSRF header. Success returns 204 and an unknown zone
returns 422. A change in Settings takes effect on the next request.

Use [the date helpers](../core/dates.py) for displayed times. `list_date` shows today's
time, “Yesterday”, a recent weekday or a short date. `long_date`, `clock_time` and
`short_date` use the user's zone too. Pass UTC datetimes. Naive datetimes count as UTC.

## Keep an editor open during live updates

If a new message arrives while someone is editing a note, leave their draft alone.

1. Wrap the data in [live_pane](../core/components/live.py). Read `store.current_watermark`
   in the same `dbwork.read` as the data so both describe the same version.
2. Start the refresh handler with
   `await unchanged_response(request, dbwork, mailbox_id, folder_fids=[...])`.
   [The pane helpers](../core/panes.py) return a 204 when the folders haven't changed
   since the watermark. Otherwise render the new content.
3. Mark an open editor `data-live-editing`. [live.js](../static/js/live.js) skips replacing
   a pane containing that marker. Set `data-live-check` to a URL that checks the item in
   the signed-in mailbox, or `NOTHING_TO_CHECK` for a new item. Without a check, every
   mailbox change can show the “changed elsewhere” notice.
4. Return `version_check_response(current, held)` from the check URL. It returns 204 for
   an unchanged item or 200 with `changed` or `gone`. An ID outside the mailbox must look
   exactly like a missing item.

## Add an admin page

Administration has separate permissions, styles and scripts. It has no launcher tile or
`/live` stream. Every `/admin` path goes through [the gate](admin/gate.py). Register
the route and a `Panel` in [PANELS](admin/views.py). A panel without a handler shows a
placeholder. Render with `admin_page` in [pages.py](admin/pages.py) and mark state-changing
handlers `@sensitive`. The admin content security policy blocks inline styles.
