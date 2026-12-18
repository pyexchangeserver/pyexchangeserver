# Protocol coverage

What the server implements of Exchange ActiveSync (EAS), Exchange Web Services (EWS) and Autodiscover, which
clients it is built for, and how it is checked against Microsoft's own conformance tests. The lists were read
from the code's dispatch tables; they are not a claim that every option of every command is covered. The
specifications the code follows are listed in [protocol-specs.md](protocol-specs.md).

## Client support

The target is Apple's built-in clients. Nothing else is supported or tested.

| Client | Protocol | State |
|---|---|---|
| iPhone and iPad: Mail, Calendar, Contacts, Reminders, Notes | EAS, protocol version 16.1 (16.0 is also accepted) | Built for; replayed against recordings of a real iPhone |
| Mac: Mail, Calendar, Contacts, Reminders, Notes | EWS, with Autodiscover | Built for; replayed against recordings of a real Mac |
| Web browser | The built-in web UI | Webmail, calendar, contacts, reminders, notes, settings |
| Standard mail clients (Thunderbird and the like) | Authenticated SMTP submission on 587 and 465 only | Sending works; there is no IMAP or POP3 server, so they cannot read mail |
| Outlook for Mac | EWS | **Not supported.** It needs a Microsoft 365 activation and loops on Microsoft's cloud discovery before it will use a server |
| Outlook for Windows, Android Mail, other EAS clients | EAS or EWS | Not tested. They may work for basic mail; nothing is promised |

The server speaks only the protocol versions Apple's clients use. EAS versions older than 16.0 are refused with
the standard "unsupported version" answer. Authentication is HTTP Basic over TLS; NTLM, Negotiate and OAuth are
not implemented. The project is young and has one maintainer. A real-device finding is worth more than a
passing test, so reports from an iPhone or a Mac are welcome.

## Exchange ActiveSync

The endpoint is `/Microsoft-Server-ActiveSync`. The `OPTIONS` answer advertises protocol versions 16.0 and 16.1
and the commands below.

| Command | State |
|---|---|
| FolderSync | Implemented, including the recipient-information-cache folder |
| FolderCreate, FolderUpdate, FolderDelete | Implemented |
| Sync | Implemented: priming, window size, Add/Change/Delete from the client, body preferences and truncation, `MoreAvailable`, soft delete, filter types, 16.1 draft attachments, conflict handling |
| GetItemEstimate | Implemented, including filter types |
| Ping | Implemented as a long poll woken by the notification bus (a held request is not an ordinary command) |
| Provision | Implemented with a permissive policy; remote wipe is not |
| Settings | Device information, user information and the full Out-of-Office settings |
| ItemOperations | Fetch (by server id, long id, or file reference with byte ranges) and EmptyFolderContents, Move; the answer is limited in size |
| Search | Mailbox and GAL searches |
| Find | The 16.1 mailbox find |
| ResolveRecipients | Including free/busy availability |
| SendMail, SmartReply, SmartForward | Implemented; SmartReply relays the client's MIME and does not append the original text itself. EAS has no deferred-send field in these commands ([MS-ASCMD] 2.2.1.17), so a message sent over EAS always goes at once; "send later" is for the web and EWS (below) |
| MeetingResponse | Accept, tentative, decline, for a whole meeting or one occurrence |
| MoveItems | Implemented |

Data classes served over Sync: email (with meeting requests, conversations and categories), calendar (with
recurrence, exceptions and time zones), contacts, tasks (including repeating tasks) and notes. Bodies are
chosen and truncated as the AirSyncBase body preferences ask.

Not implemented: `GetAttachment` (attachments are fetched through ItemOperations), `ValidateCert` and S/MIME,
`Autodiscover` over SOAP, SMS, and remote-wipe enforcement. The sharing-related and rights-management parts of
the specifications are out of scope.

## Exchange Web Services

The endpoint is `/EWS/Exchange.asmx`. The operations registered (47) are, by area:

| Area | Operations |
|---|---|
| Folders | CreateFolder, GetFolder, FindFolder, UpdateFolder, MoveFolder, CopyFolder, DeleteFolder, EmptyFolder |
| Items | CreateItem, GetItem, FindItem, UpdateItem, DeleteItem, MoveItem, CopyItem, SendItem, MarkAllItemsAsRead, MarkAsJunk |
| Attachments | GetAttachment, CreateAttachment, DeleteAttachment |
| Synchronisation | SyncFolderHierarchy, SyncFolderItems |
| Notifications | Subscribe, Unsubscribe, GetEvents, GetStreamingEvents |
| Directory and availability | ResolveNames, ExpandDL, GetUserAvailability, GetRooms, GetRoomLists |
| Out of Office and rules | GetUserOofSettings, SetUserOofSettings, GetInboxRules, UpdateInboxRules (the same rules the webmail editor manages; forward, redirect and reply destinations are validated and capped as in webmail, and a change that adds or enables one sends the account a notice mail) |
| Delegation | AddDelegate, GetDelegate, UpdateDelegate, RemoveDelegate |
| Configuration | GetServiceConfiguration, GetServerTimeZones, GetUserConfiguration, CreateUserConfiguration, UpdateUserConfiguration, DeleteUserConfiguration |

### Deferred send (send later)

A message sent over EWS (SendItem, UpdateItem or CreateItem with `SendOnly` / `SendAndSaveCopy`) that carries
`PidTagDeferredSendTime` (property tag `0x3FEF`, `SystemTime`, [MS-OXOMSG] 2.2.1.51) with a time in the future is
held, not sent: it sits in the **Outbox** (as in Exchange) until the time, and then goes out like any send and
lands in Sent Items. The queue is the same one the web's "Send later" uses ([send-later.md](send-later.md)), so
the message survives a restart, is checked again at its time (the account must still be active, the From still
the user's, the domain still hosted, the limits still respected) and is sent within about a minute of it. A time
at or before now sends at once; one more than 365 days ahead is refused with `ErrorInvalidRequest`. Sending the
item again with another time changes the time; with the time cleared it is sent now; deleting it from the
Outbox cancels it. `SaveItemToFolder` / `SendAndSaveCopy` decide whether the Sent copy is filed when it goes.

What is **not** modelled: only the absolute time is read (`PidTagDeferredSendNumber` / `Units`, the relative
form, are ignored); a delegate sending from someone else's mailbox with a deferred time is refused with
`ErrorSendAsDenied` (the queue re-checks the *owner* at the time, and does not remember a delegate's right to
send on their behalf); a message created with a deferred time is not checked for its From until its time (the
check at the time refuses it, the message goes back to Drafts and the client is not told); Outlook's
"recall" and delay-delivery *rules* are not implemented; the Outbox is not synchronised over EAS.

Item types served: messages, calendar items and meeting messages (requests, responses, cancellations),
contacts, distribution lists, tasks (including repeating ones), posts and notes. Query strings (a subset of
AQS) and restrictions work in FindItem. Delegates, folder permissions and the `ExchangeImpersonation` header are supported in the shapes the
Interop tests exercise. An operation not in the table answers with the standard "not implemented" fault.

The EWS specifications define about 130 operations, so most are not built; the ones Apple's clients and
Microsoft's suites use are.

## Autodiscover

* **POX, POST `/autodiscover/autodiscover.xml`** (path matched case-insensitively), authenticated with Basic.
  It answers the `mobilesync` schema (what iOS asks for, with the ActiveSync URL) and the `outlook/2006a`
  schema (what macOS system apps ask for: an `EXPR` block with the EWS, ActiveSync and Out-of-Office URLs and
  Basic authentication). Any other schema gets the standard error 601.
* **JSON v2, GET `/autodiscover/autodiscover.json?Email=&Protocol=`**, anonymous. Protocols `ews`,
  `activesync` and `autodiscoverv1` return their URL; anything else is a 400.
* **SOAP Autodiscover is not implemented.**

The advertised host comes from `PYEXCHANGE_EXTERNAL_HOST` or, when that is not set, from the request's `Host`
header. The DNS records that make a client find the server are in the DNS guide.

## What the web UI and SMTP add

The web UI and the SMTP listeners are not Microsoft protocols and are not part of the Interop suites. They are
checked by the project's own tests ([testing.md](testing.md)) and described in [architecture.md](architecture.md).

Authenticated submission uses STARTTLS on port 587 or implicit TLS on port 465. Port 25 receives
mail by default. A device that requires submission on port 25 can use AUTH after STARTTLS if the
operator enables `PYEXCHANGE_SMTP_MX_AUTH=1` and provides a TLS certificate and key.

Internationalised mail (RFC 6531 and RFC 6532) is supported end to end:

* Port 25, 587 and 465 offer `SMTPUTF8` and `8BITMIME` and accept non-ASCII local parts and domains.
* A domain is kept and matched as its IDNA 2008 A-label (`xn--...`), so `bücher.example` and
  `xn--bcher-kva.example` are one domain; a non-ASCII local part is kept as given and compared with ASCII
  letters folded only. Accounts and aliases may be such addresses (`add-alias`, the admin panel).
* Messages with raw UTF-8 headers are stored, shown by EAS, EWS and the web UI, and DKIM-signed and verified
  as received; DKIM keys and `d=` use the A-label.
* The relay sends `SMTPUTF8` (and `BODY=8BITMIME`) when an address or header needs it and the next hop offers
  it. When it does not, the recipients fail permanently (there is no downgrade, RFC 6531 section 3.2) and the
  sender gets a bounce with status `5.6.7`. A domain that is only internationalised goes as its A-label and needs
  no extension. ASCII-only mail is sent as before.
* Mail composed by the server (EAS, EWS, web compose) to such an address carries raw UTF-8 address headers.

## Microsoft Interop test suites

Microsoft publishes its protocol conformance suites as the OfficeDev
[Interop-TestSuites](https://github.com/OfficeDev/Interop-TestSuites). The repository runs the ones that apply
to this server on `windows-latest` GitHub runners: each workflow builds Microsoft's suite, starts this server on
loopback TLS, and runs a selection of the suite's test cases against it. The suites are the acceptance gate for
protocol code: a change to the protocol layers is merged only when the relevant workflows are green. Each
workflow is started by hand (`workflow_dispatch`) and also runs on a push to `main` that changes `interop/` or
the workflow file itself; an ordinary change to `src/` does not start them, so they are dispatched before a
merge.

The files are `.github/workflows/interop-*.yml`, and the harness code is under `interop/`. The selection in
each workflow is a comma-separated list of case names, each used as a filter on the suite's test method names.
The case counts below are the ones the workflows record for the last green runs; the filter entries are
counted in the right-hand column.

| Workflow | Suites (cases selected) | Cases | Filter entries |
|---|---|---:|---:|
| `interop-msascmd.yml` | MS-ASCMD (218 of 268) | 218 | 176 (nine are whole scenarios) |
| `interop-eas-small.yml` | MS-ASHTTP 15, MS-ASPROV 5, MS-ASNOTE 9, MS-ASCNTC 13 | 42 | 42 |
| `interop-eas-mail-pim.yml` | MS-ASEMAIL 46, MS-ASCAL 15, MS-ASTASK 26, MS-ASAIRS 10 | 97 | 114 |
| `interop-ews.yml` | MS-OXWSATT, MS-OXWSCONT, MS-OXWSCORE, MS-OXWSFOLD, MS-OXWSTASK, MS-OXWSMSG, MS-OXWSSYNC, MS-OXWSMTGS | 269 | 303 |

That is 626 selected cases across 17 suites; the full suites hold about 1000 EAS and EWS cases between them.
The filter entries and the recorded case counts differ where an entry matches no case or one case is named
twice; the workflow header comments hold the counts, and the suites' own result files are the final word. The
18th EWS protocol, MS-OXWSITEMID, has no test cases of its own and is exercised through MS-OXWSCORE.

A case left out of a selection carries a one-line reason in a comment above its list. Never remove a case, edit
a list or change anything under `interop/` to make a run green; a failing case is a finding about the server.
Two more workflows are started by hand only: `windows-smoke.yml` boots the server on Windows and checks that it
answers, and `ci.yml` runs the linters, the type checker and the tests on Linux.

### Known gaps in the suites

The cases still out of the selections fall into a few groups:

* **Features not built.** HTML body transforms (`ConvertHtmlCodePageToUTF8`, `AddBlankTargetToLinks`,
  `BlockExternalImages`, `FilterHtmlContent`); ItemOperations multipart responses; ValidateCert; remote wipe
  and policy-status paths; Rights Management; SMS; S/MIME.
* **Cases that need the Microsoft lab.** Some meeting cases name Microsoft's lab time zone, or depend on a
  delegate routing set-up; a few need an Exchange feature (UM voice mail, embedded OLE attachments) that has no
  counterpart here.
* **Protocol versions.** Cases that apply only to EAS 14.x skip themselves at 16.1.
* **Behaviour differences chosen on purpose.** For example, a case that expects a sender's read receipt is not
  selected, because the server never sends read receipts for received mail.

Where the real client and the specification disagree, the server follows what Apple's clients send; the
recordings in `tests/device/real/` are the evidence for that.
