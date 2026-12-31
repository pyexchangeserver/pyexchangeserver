# Which clients and features work?

[Add one Exchange account](getting-started.md) to your iPhone and Mac to use **Mail, Calendar,
Contacts, Reminders and Notes**. You can also use all five apps in a browser. If a change
reaches your phone but misses your Mac, the table below tells you which protocol to check.

| Where you're working | How it connects | What we check |
|---|---|---|
| iPhone or iPad | [Exchange ActiveSync](#exchange-activesync) (EAS 16.1 or 16.0) | Command tests and recordings from an iPhone |
| Mac | [Exchange Web Services](#exchange-web-services) (EWS) | SOAP tests and recordings from a Mac |
| Adding an account | [Autodiscover](#autodiscover) | The addresses and authentication methods returned to each client |
| Web browser | Built-in web apps | [The project's test suite](testing.md) |
| A device that only needs to send mail | [SMTP submission](#smtp-and-international-addresses) | STARTTLS on 587 and implicit TLS on 465 |

If you've turned on two-step sign-in, create a separate [app password](operations.md#app-passwords)
for each device. EAS, EWS and authenticated Autodiscover use HTTP Basic over TLS. The server has no
NTLM, Negotiate or OAuth support.

**Before you switch clients**, keep these limits in mind. There's no IMAP or POP3 server, so a
mail app that needs either one can only send. Outlook for Mac is unsupported. Its activation and
Microsoft cloud discovery can prevent it from ever contacting this server. Outlook for Windows,
Android mail apps and other Exchange clients are untested.

The tables below list the commands the server recognises. Some options have limits. We check
[real device recordings](../tests/device/real/) alongside [Microsoft's protocol tests](#microsoft-interop-test-suites).
They cover particular conversations and software versions. If a device behaves differently, please
report the OS version, the app and the steps to reproduce it. Keep private messages, passwords and
raw recordings out of the report.

## Autodiscover

When an account won't connect, check the [DNS records](dns-and-deliverability.md) and the mail
host of the **primary domain**. Autodiscover directs all clients to that host. Before one is
configured, the server uses the request's `Host` header.

| Request | What the server returns |
|---|---|
| Authenticated XML (POX) `POST /autodiscover/autodiscover.xml` | For `mobilesync`, the ActiveSync URL. For `outlook/2006a`, an `EXPR` block with the EWS, ActiveSync and Out of Office URLs and Basic authentication. Other schemas get error 601. The path is case-insensitive. |
| Anonymous JSON v2 `GET /autodiscover/autodiscover.json?Email=&Protocol=` | The URL for `ews`, `activesync` or `autodiscoverv1`. Other protocols get HTTP 400. |

SOAP Autodiscover isn't available.

## Exchange ActiveSync

Send `OPTIONS` to `/Microsoft-Server-ActiveSync` to see the supported versions and commands.
Versions before 16.0 get an unsupported-version response.

| Command | What you can do |
|---|---|
| FolderSync | List folders and track changes, including the recipient information cache. |
| FolderCreate, FolderUpdate, FolderDelete | Create, rename, move or delete folders. |
| Sync | Start a sync, add, change or delete items, page through changes with a window size and `MoreAvailable`, apply filters, handle conflicts and soft deletes, choose body formats and truncation, and sync draft attachments in 16.1. |
| GetItemEstimate | Estimate changes using the chosen filter. |
| Ping | Wait for a change. A notification wakes the pending request. |
| Provision | Negotiate a permissive policy. Remote wipe isn't enforced. |
| Settings | Exchange device and user details and manage Out of Office. |
| ItemOperations | Fetch by server ID, long ID or file reference, including byte ranges. Move items or empty folders. Responses have a size limit. |
| Search | Search a mailbox or the global address list (GAL). |
| Find | Search a mailbox using the 16.1 command. |
| ResolveRecipients | Look up recipients and free/busy information. |
| SendMail, SmartReply, SmartForward | Send immediately. SmartReply passes along the client's MIME, so the client includes any quoted text. |
| MeetingResponse | Accept, tentatively accept or decline a meeting or a single occurrence. |
| MoveItems | Move items between folders. |

`Sync` carries mail (including meeting requests, conversations and categories), appointments
(including recurrence, exceptions and time zones), contacts, tasks (including repeats) and notes.
AirSyncBase preferences control the body format and how much of each body to return.

For attachments, use `ItemOperations`. The older `GetAttachment` command, `ValidateCert`, S/MIME,
SMS, rights management and the sharing extensions aren't implemented. EAS send commands have no
deferred time field (MS-ASCMD section 2.2.1.17). Use webmail or EWS to schedule delivery.

## Exchange Web Services

The Mac sends SOAP requests to `/EWS/Exchange.asmx`. These are the 46 request names in the
[operation registry](../src/pyexchangeserver/ews/operations/).

| Area | Operations |
|---|---|
| Folders | CreateFolder, GetFolder, FindFolder, UpdateFolder, MoveFolder, CopyFolder, DeleteFolder, EmptyFolder |
| Items | CreateItem, GetItem, FindItem, UpdateItem, DeleteItem, MoveItem, CopyItem, SendItem, MarkAllItemsAsRead, MarkAsJunk |
| Attachments | GetAttachment, CreateAttachment, DeleteAttachment |
| Synchronisation | SyncFolderHierarchy, SyncFolderItems |
| Notifications | Subscribe, Unsubscribe, GetEvents, GetStreamingEvents |
| Directory and availability | ResolveNames, ExpandDL, GetUserAvailabilityRequest, GetRooms, GetRoomLists |
| Out of Office and rules | GetUserOofSettingsRequest, SetUserOofSettingsRequest, GetInboxRules, UpdateInboxRules |
| Delegation | AddDelegate, GetDelegate, UpdateDelegate, RemoveDelegate |
| Configuration | GetServiceConfiguration, GetServerTimeZones, GetUserConfiguration, CreateUserConfiguration, UpdateUserConfiguration, DeleteUserConfiguration |

EWS handles messages, calendar items, meeting requests, responses and cancellations, contacts,
distribution lists, tasks (including repeats), posts and notes. `FindItem` accepts restrictions
and a subset of Advanced Query Syntax (AQS). Delegate access, folder permissions and the
`ExchangeImpersonation` header cover the cases exercised by the Interop tests.

**Check the response body too.** For an unsupported operation the server can return HTTP 200 with
`ResponseClass="Error"` and `ErrorInvalidRequest`. This keeps clients from repeatedly trying the
same request.

**Sending a stored draft.** `SendItem`, and `UpdateItem` with `SendOnly` or `SendAndSaveCopy`, give the
message the time it is sent as its `Date`. A finished message passed to `CreateItem` keeps its own.
A draft can name somebody who has no address yet, as typed on a phone or in webmail. Sending it then
gets `ErrorInvalidRecipients`. Nobody receives it, and the draft stays.

`UpdateInboxRules` changes the same [rules](rules-editor.md) you see in webmail. Both check and
limit forward, redirect and reply destinations. Adding or enabling one sends the account and
the admins a notice.

### Deferred send (send later)

EWS and [webmail](send-later.md) share a persistent queue. Set `PidTagDeferredSendTime` (property
`0x3FEF`, `SystemTime`, MS-OXOMSG section 2.2.1.51) on a message sent with `SendItem`, or with `CreateItem`
or `UpdateItem` using `SendOnly` or `SendAndSaveCopy`.

- **Schedule.** Choose a time up to 365 days ahead. A later date gets `ErrorInvalidRequest`.
  A time that's already passed sends immediately. The server ignores relative delays specified
  with `PidTagDeferredSendNumber` and `PidTagDeferredSendUnits`.
- **Change your mind.** The message stays in Outbox through restarts. Send it again with a new
  time to reschedule, clear the time and send to deliver now, or delete it to cancel. EAS doesn't
  sync Outbox.
- **At delivery.** Usually within a minute of the scheduled time, the server checks the account,
  From address, hosted domain and limits again. `SaveItemToFolder` and `SendAndSaveCopy` control
  the copy in Sent Items. A newly created scheduled message may first have its From address
  checked here. If that check fails, look in Drafts. The client gets no immediate error.

A delegate scheduling from someone else's mailbox gets `ErrorSendAsDenied`. The queue checks the
owner's permissions at delivery time and doesn't retain a delegate's rights. Outlook recall and
delay-delivery rules aren't supported.

## SMTP and international addresses

For sending from an app, use authenticated submission on 587 or 465. Other mail servers deliver
to port 25. If a device can only submit on 25, enable `PYEXCHANGE_SMTP_MX_AUTH=1` and configure
a TLS certificate and key. AUTH on that listener becomes available after STARTTLS.

Ports 25, 587 and 465 offer `SMTPUTF8` and `8BITMIME` (RFC 6531 and RFC 6532).

- **Addresses.** Accounts and aliases can contain non-ASCII characters. The server stores and
  compares domains as IDNA 2008 A-labels, so `bücher.example` and `xn--bcher-kva.example` match.
  It preserves the local part and folds case only for ASCII letters.
- **Messages.** The server preserves raw UTF-8 headers for display and DKIM verification and
  signing. Messages composed via EAS, EWS and webmail use UTF-8 address headers when needed.
  DKIM keys and `d=` use the A-label.
- **Delivery.** An international domain alone travels as its A-label. When a local part or header
  needs UTF-8, the relay uses `SMTPUTF8` and `BODY=8BITMIME` if the next hop supports them.
  Otherwise the sender gets a permanent `5.6.7` bounce for the affected recipients. RFC 6531
  section 3.2 rules out downgrading the message.

## Microsoft Interop test suites

We run a selection of Microsoft's [Interop-TestSuites](https://github.com/OfficeDev/Interop-TestSuites)
against the server over loopback TLS on Windows. The [workflows](../.github/workflows/) run on
matching pull requests and pushes to `main`, including changes under `src/`. You can also start them
manually. Check the relevant results before merging a protocol change.

The workflow comments record **626 selected cases across 17 suites** out of roughly a thousand
available cases. The suite's result file gives the count for a particular run. Filters can name
a scenario with several cases, overlap or match nothing.

| Workflow | Suites (cases selected) | Cases | Filter entries |
|---|---|---:|---:|
| `interop-msascmd.yml` | MS-ASCMD (218 of 268) | 218 | 176 (nine are whole scenarios) |
| `interop-eas-small.yml` | MS-ASHTTP 15, MS-ASPROV 5, MS-ASNOTE 9, MS-ASCNTC 13 | 42 | 42 |
| `interop-eas-mail-pim.yml` | MS-ASEMAIL 46, MS-ASCAL 15, MS-ASTASK 26, MS-ASAIRS 10 | 97 | 114 |
| `interop-ews.yml` | MS-OXWSATT, MS-OXWSCONT, MS-OXWSCORE, MS-OXWSFOLD, MS-OXWSTASK, MS-OXWSMSG, MS-OXWSSYNC, MS-OXWSMTGS | 269 | 303 |

MS-OXWSITEMID has no separate cases. MS-OXWSCORE exercises it. The Windows smoke test and Linux
CI run separately. See [how to run the tests](testing.md) and the [specification index](protocol-specs.md).

### Why some cases are missing

The workflow comments explain each exclusion. The most common reasons fall into four groups.

- Some tests require HTML transforms (`ConvertHtmlCodePageToUTF8`, `AddBlankTargetToLinks`,
  `BlockExternalImages`, `FilterHtmlContent`), multipart `ItemOperations` responses, certificate
  validation, remote wipe, policy status, rights management, SMS or S/MIME.
- Some meetings assume a Microsoft lab time zone or delegate routing setup. Others depend on
  features such as unified messaging voicemail or embedded OLE attachments.
- EAS 14.x cases may skip themselves at 16.1.
- The server deliberately never sends read receipts for received mail. Some cases expect them.

If a selected case fails, investigate the server. Keep the selection and `interop/` harness intact.
When Apple's clients differ from the written specification, use recordings to check what the
client actually sends.
