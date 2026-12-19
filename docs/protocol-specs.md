# Microsoft protocol specifications

Use this index when you have a question about a request or a field on the wire.
For what actually works with an iPhone or Mac, see [protocol coverage](protocol-coverage.md).

## Where to start

Find the document ID below, then follow its link in the relevant section. For example, if a
repeating reminder skips a week on an iPhone, look up `Recurrence` in **MS-ASTASK**.
To see how that same task reaches a Mac, check **MS-OXWSTASK**.

| What you're working on | iPhone and iPad | Mac | Shared definitions |
|---|---|---|---|
| Adding the account | MS-ASHTTP | MS-OXWSCORE | MS-OXDISCO |
| Syncing changes | MS-ASCMD, MS-ASWBXML | MS-OXWSSYNC, MS-OXWSNTIF | MS-OXCFXICS |
| Mail and attachments | MS-ASEMAIL, MS-ASAIRS | MS-OXWSMSG, MS-OXWSATT | MS-OXOMSG, MS-OXCMAIL |
| Calendar invitations | MS-ASCAL, MS-ASCMD | MS-OXWSMTGS, MS-OXWAVLS | MS-OXOCAL, MS-OXCICAL |
| Contacts | MS-ASCNTC | MS-OXWSCONT | MS-OXOCNTC |
| Reminders | MS-ASTASK | MS-OXWSTASK | MS-OXOTASK, MS-OXORMDR |
| Notes | MS-ASNOTE | MS-OXWSCORE, MS-OXWSXPROP | MS-OXONOTE |
| Property names and types | MS-ASDTYPE | MS-OXWSCDATA | MS-OXPROPS, MS-OXCDATA |

The links open Microsoft's Open Specifications. The dates identify the editions used during
development. Microsoft may have published a newer revision since then. Its distribution notice
allows excerpts, so the complete documents stay on Microsoft's site. Some describe related
formats or other clients. An entry here doesn't mean the server implements that protocol.

- [Exchange ActiveSync](#exchange-activesync)
- [Exchange Web Services](#exchange-web-services)
- [Items and folders](#items-and-folders)
- [Store and data formats](#store-and-data-formats)
- [Autodiscover and related protocols](#autodiscover-and-related-protocols)
- [Standards support](#standards-support)

## Exchange ActiveSync

| Spec | Title | Release used |
|---|---|---|
| [MS-ASAIRS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asairs/) | Exchange ActiveSync: AirSyncBase Namespace Protocol | May 20, 2025 |
| [MS-ASCAL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-ascal/) | Exchange ActiveSync: Calendar Class Protocol | May 20, 2025 |
| [MS-ASCMD](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-ascmd/) | Exchange ActiveSync: Command Reference Protocol | May 20, 2025 |
| [MS-ASCNTC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-ascntc/) | Exchange ActiveSync: Contact Class Protocol | May 20, 2025 |
| [MS-ASCON](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-ascon/) | Exchange ActiveSync: Conversations Protocol | May 20, 2025 |
| [MS-ASDOC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asdoc/) | Exchange ActiveSync: Document Class Protocol | May 20, 2025 |
| [MS-ASDTYPE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asdtype/) | Exchange ActiveSync: Data Types | May 20, 2025 |
| [MS-ASEMAIL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asemail/) | Exchange ActiveSync: Email Class Protocol | May 20, 2025 |
| [MS-ASHTTP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-ashttp/) | Exchange ActiveSync: HTTP Protocol | May 20, 2025 |
| [MS-ASMS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asms/) | Exchange ActiveSync: Short Message Service (SMS) | May 20, 2025 |
| [MS-ASNOTE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asnote/) | Exchange ActiveSync: Notes Class Protocol | May 20, 2025 |
| [MS-ASPROV](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asprov/) | Exchange ActiveSync: Provisioning Protocol | May 20, 2025 |
| [MS-ASRM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-asrm/) | Exchange ActiveSync: Rights Management Protocol | May 20, 2025 |
| [MS-ASTASK](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-astask/) | Exchange ActiveSync: Tasks Class Protocol | May 20, 2025 |
| [MS-ASWBXML](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-aswbxml/) | Exchange ActiveSync: WAP Binary XML (WBXML) | May 20, 2025 |

## Exchange Web Services

| Spec | Title | Release used |
|---|---|---|
| [MS-OXWAVLS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwavls/) | Availability Web Service Protocol | May 20, 2025 |
| [MS-OXWCONFIG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwconfig/) | Web Service Configuration Protocol | May 20, 2025 |
| [MS-OXWMT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwmt/) | Mail Tips Web Service Extensions | May 20, 2025 |
| [MS-OXWOAB](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwoab/) | Offline Address Book (OAB) Retrieval File Format | May 20, 2025 |
| [MS-OXWOOF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwoof/) | Out of Office (OOF) Web Service Protocol | May 20, 2025 |
| [MS-OXWSADISC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsadisc/) | Autodiscover Publishing and Lookup SOAP-Based Web | May 20, 2025 |
| [MS-OXWSARCH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsarch/) | Archiving Web Service Protocol | May 20, 2025 |
| [MS-OXWSATT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsatt/) | Attachment Handling Web Service Protocol | May 20, 2025 |
| [MS-OXWSBTRF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsbtrf/) | Bulk Transfer Web Service Protocol | May 20, 2025 |
| [MS-OXWSCDATA](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscdata/) | Common Web Service Data Types | May 20, 2025 |
| [MS-OXWSCEXT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscext/) | Client Extension Web Service Protocol | May 20, 2025 |
| [MS-OXWSCONT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscont/) | Contacts Web Service Protocol | May 20, 2025 |
| [MS-OXWSCONV](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsconv/) | Conversations Web Service Protocol | May 20, 2025 |
| [MS-OXWSCORE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscore/) | Core Items Web Service Protocol | May 20, 2025 |
| [MS-OXWSCOS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscos/) | Unified Contact Store Web Service Protocol | May 20, 2025 |
| [MS-OXWSCVTID](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwscvtid/) | Convert Item Identifier Web Service Protocol | May 20, 2025 |
| [MS-OXWSDLGM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsdlgm/) | Delegate Access Management Web Service Protocol | May 20, 2025 |
| [MS-OXWSDLIST](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsdlist/) | Distribution List Creation and Usage Web Service Protocol | May 20, 2025 |
| [MS-OXWSEDISC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsedisc/) | Electronic Discovery (eDiscovery) Web Service Protocol | May 20, 2025 |
| [MS-OXWSFOLD](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsfold/) | Folders and Folder Permissions Web Service Protocol | May 20, 2025 |
| [MS-OXWSGNI](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsgni/) | Nonindexable Item Web Service Protocol | May 20, 2025 |
| [MS-OXWSGTRM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsgtrm/) | Get Rooms List Web Service Protocol | May 20, 2025 |
| [MS-OXWSGTZ](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsgtz/) | Get Server Time Zone Web Service Protocol | May 20, 2025 |
| [MS-OXWSITEMID](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsitemid/) | Web Service Item ID Algorithm | May 20, 2025 |
| [MS-OXWSLVID](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwslvid/) | Federated Internet Authentication Web Service Protocol | May 20, 2025 |
| [MS-OXWSMSG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsmsg/) | Email Message Types Web Service Protocol | May 20, 2025 |
| [MS-OXWSMSHR](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsmshr/) | Folder Sharing Web Service Protocol | May 20, 2025 |
| [MS-OXWSMTGS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsmtgs/) | Calendaring Web Service Protocol | May 20, 2025 |
| [MS-OXWSMTRK](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsmtrk/) | Message Tracking Web Service Protocol | May 20, 2025 |
| [MS-OXWSNTIF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsntif/) | Notifications Web Service Protocol | May 20, 2025 |
| [MS-OXWSOLPS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsolps/) | Online Personal Search Web Service Protocol | May 20, 2025 |
| [MS-OXWSPED](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsped/) | Password Expiration Date Web Service Protocol | May 20, 2025 |
| [MS-OXWSPERS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwspers/) | Persona Web Service Protocol | May 20, 2025 |
| [MS-OXWSPHOTO](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsphoto/) | Photo Web Service Protocol | May 20, 2025 |
| [MS-OXWSPOST](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwspost/) | Post Items Web Service Protocol | May 20, 2025 |
| [MS-OXWSPSNTIF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwspsntif/) | Push Notifications Web Service Protocol | May 20, 2025 |
| [MS-OXWSRSLNM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsrslnm/) | Resolve Recipient Names Web Service Protocol | May 20, 2025 |
| [MS-OXWSRULES](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsrules/) | Inbox Rules Web Service Protocol | May 20, 2025 |
| [MS-OXWSSMBX](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwssmbx/) | Site Mailbox Web Service Protocol | May 20, 2025 |
| [MS-OXWSSRCH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwssrch/) | Mailbox Search Web Service Protocol | May 20, 2025 |
| [MS-OXWSSYNC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwssync/) | Mailbox Contents Synchronization Web Service Protocol | May 20, 2025 |
| [MS-OXWSTASK](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwstask/) | Tasks Web Service Protocol | May 20, 2025 |
| [MS-OXWSURPT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsurpt/) | Retention Tag Web Service Protocol | May 20, 2025 |
| [MS-OXWSUSRCFG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsusrcfg/) | User Configuration Web Service Protocol | May 20, 2025 |
| [MS-OXWSXPROP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwsxprop/) | Extended Properties Structure | May 20, 2025 |
| [MS-OXWUMS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxwums/) | Voice Mail Settings Web Service Protocol | May 20, 2025 |

## Items and folders

| Spec | Title | Release used |
|---|---|---|
| [MS-OXOABK](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxoabk/) | Address Book Object Protocol | May 20, 2025 |
| [MS-OXOABKT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxoabkt/) | Address Book User Interface Templates Protocol | May 20, 2025 |
| [MS-OXOAB](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxoab/) | Offline Address Book (OAB) File Format and Schema | May 20, 2025 |
| [MS-OXOCAL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxocal/) | Appointment and Meeting Object Protocol | May 20, 2025 |
| [MS-OXOCFG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxocfg/) | Configuration Information Protocol | May 20, 2025 |
| [MS-OXOCNTC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxocntc/) | Contact Object Protocol | May 20, 2025 |
| [MS-OXODLGT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxodlgt/) | Delegate Access Configuration Protocol | May 20, 2025 |
| [MS-OXODOC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxodoc/) | Document Object Protocol | May 20, 2025 |
| [MS-OXOFLAG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxoflag/) | Informational Flagging Protocol | May 20, 2025 |
| [MS-OXOJRNL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxojrnl/) | Journal Object Protocol | May 20, 2025 |
| [MS-OXOMSG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxomsg/) | Email Object Protocol | May 20, 2025 |
| [MS-OXONOTE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxonote/) | Note Object Protocol | May 20, 2025 |
| [MS-OXOPFFB](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxopffb/) | Public Folder-Based Free/Busy Protocol | September 14, 2016 |
| [MS-OXOPOST](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxopost/) | Post Object Protocol | May 20, 2025 |
| [MS-OXORMDR](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxormdr/) | Reminder Settings Protocol | May 20, 2025 |
| [MS-OXORMMS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxormms/) | Rights-Managed Email Object Protocol | May 20, 2025 |
| [MS-OXORSS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxorss/) | RSS Object Protocol | May 20, 2025 |
| [MS-OXORULE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxorule/) | Email Rules Protocol | May 20, 2025 |
| [MS-OXOSFLD](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxosfld/) | Special Folders Protocol | May 20, 2025 |
| [MS-OXOSMIME](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxosmime/) | S/MIME Email Object Algorithm | May 20, 2025 |
| [MS-OXOSMMS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxosmms/) | Short Message Service (SMS) and Multimedia Messaging | August 20, 2024 |
| [MS-OXOSRCH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxosrch/) | Search Folder List Configuration Protocol | May 20, 2025 |
| [MS-OXOTASK](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxotask/) | Task-Related Objects Protocol | May 20, 2025 |
| [MS-OXOUM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxoum/) | Voice Mail and Fax Objects Protocol | May 20, 2025 |

## Store and data formats

| Spec | Title | Release used |
|---|---|---|
| [MS-OXCDATA](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcdata/) | Data Structures | May 20, 2025 |
| [MS-OXCEXT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcext/) | Client Extension Message Object Protocol | May 20, 2025 |
| [MS-OXCFOLD](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcfold/) | Folder Object Protocol | May 20, 2025 |
| [MS-OXCFXICS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcfxics/) | Bulk Data Transfer Protocol | May 20, 2025 |
| [MS-OXCICAL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcical/) | iCalendar to Appointment Object Conversion Algorithm | May 20, 2025 |
| [MS-OXCMAIL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcmail/) | RFC 2822 and MIME to Email Object Conversion Algorithm | May 20, 2025 |
| [MS-OXCMAPIHTTP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcmapihttp/) | Messaging Application Programming Interface (MAPI) | May 20, 2025 |
| [MS-OXCMSG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcmsg/) | Message and Attachment Object Protocol | May 20, 2025 |
| [MS-OXCNOTIF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcnotif/) | Core Notifications Protocol | May 20, 2025 |
| [MS-OXCPERM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcperm/) | Exchange Access and Operation Permissions Protocol | May 20, 2025 |
| [MS-OXCPRPT](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcprpt/) | Property and Stream Object Protocol | May 20, 2025 |
| [MS-OXCROPS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcrops/) | Remote Operations (ROP) List and Encoding Protocol | May 20, 2025 |
| [MS-OXCRPC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcrpc/) | Wire Format Protocol | May 20, 2025 |
| [MS-OXCSPAM](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcspam/) | Spam Confidence Level Protocol | May 20, 2025 |
| [MS-OXCSTOR](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxcstor/) | Store Object Protocol | May 20, 2025 |
| [MS-OXCTABL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxctabl/) | Table Object Protocol | May 20, 2025 |

## Autodiscover and related protocols

| Spec | Title | Release used |
|---|---|---|
| [MS-MCI](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-mci/) | Microsoft ZIP (MSZIP) Compression and Decompression | October 17, 2016 |
| [MS-OXABREF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxabref/) | Address Book Name Service Provider Interface (NSPI) | May 20, 2025 |
| [MS-OXBBODY](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxbbody/) | Best Body Retrieval Algorithm | May 20, 2025 |
| [MS-OXDISCO](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxdisco/) | Autodiscover HTTP Service Protocol | May 20, 2025 |
| [MS-OXDSCLI](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxdscli/) | Autodiscover Publishing and Lookup Protocol | May 20, 2025 |
| [MS-OXIMAP4](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oximap4/) | Internet Message Access Protocol Version 4 (IMAP4) | May 20, 2025 |
| [MS-OXLDAP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxldap/) | Lightweight Directory Access Protocol (LDAP) Version 3 | May 20, 2025 |
| [MS-OXMSG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxmsg/) | Outlook Item (.msg) File Format | May 20, 2025 |
| [MS-OXNSPI](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxnspi/) | Exchange Server Name Service Provider Interface (NSPI) | May 20, 2025 |
| [MS-OXPFOAB](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxpfoab/) | Offline Address Book (OAB) Public Folder Retrieval | September 14, 2016 |
| [MS-OXPHISH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxphish/) | Phishing Warning Protocol | May 20, 2025 |
| [MS-OXPOP3](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxpop3/) | Post Office Protocol Version 3 (POP3) Extensions | May 20, 2025 |
| [MS-OXPROPS](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxprops/) | Exchange Server Protocols Master Property List | May 20, 2025 |
| [MS-OXPROTO](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxproto/) | Exchange Server Protocols System Overview | May 20, 2025 |
| [MS-OXPSVAL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxpsval/) | Email Postmark Validation Algorithm | May 20, 2025 |
| [MS-OXRTFCP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxrtfcp/) | Rich Text Format (RTF) Compression Algorithm | May 20, 2025 |
| [MS-OXRTFEX](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxrtfex/) | Rich Text Format (RTF) Extensions Algorithm | May 20, 2025 |
| [MS-OXSHARE](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxshare/) | Sharing Message Object Protocol | May 20, 2025 |
| [MS-OXSHRMSG](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxshrmsg/) | Sharing Message Attachment Schema | May 20, 2025 |
| [MS-OXSMTP](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxsmtp/) | Simple Mail Transfer Protocol (SMTP) Extensions | May 20, 2025 |
| [MS-OXTNEF](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxtnef/) | Transport Neutral Encapsulation Format (TNEF) Data | May 20, 2025 |
| [MS-OXVCARD](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-oxvcard/) | vCard to Contact Object Conversion Algorithm | May 20, 2025 |
| [MS-PATCH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-patch/) | LZX DELTA Compression and Decompression | May 20, 2025 |
| [MS-XJRNL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-xjrnl/) | Journal Record Message File Format | May 20, 2025 |
| [MS-XLOGIN](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-xlogin/) | Simple Mail Transfer Protocol (SMTP) AUTH LOGIN | May 20, 2025 |
| [MS-XOAUTH](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-xoauth/) | OAuth 2.0 Authorization Protocol Extensions | May 20, 2025 |
| [MS-XWDCAL](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-xwdcal/) | Web Distributed Authoring and Versioning (WebDAV) | June 20, 2017 |
| [MS-XWDVSEC](https://learn.microsoft.com/en-us/openspecs/exchange_server_protocols/ms-xwdvsec/) | Web Distributed Authoring and Versioning (WebDAV) | September 19, 2017 |

## Standards support

| Spec | Title | Release used |
|---|---|---|
| [MS-STANOICAL](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanoical/) | Outlook iCalendar Standards Support Version 2 | August 20, 2024 |
| [MS-STANOIMAP](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanoimap/) | Outlook Internet Message Access Protocol (IMAP) | August 20, 2024 |
| [MS-STANOPOP3](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanopop3/) | Outlook Post Office Protocol Version 3 (POP3) Standards | August 20, 2024 |
| [MS-STANXICAL](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanxical/) | Exchange iCalendar Standards Support Version 2 | May 20, 2025 |
| [MS-STANXIMAP](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanximap/) | Exchange Internet Message Access Protocol (IMAP) | May 20, 2025 |
| [MS-STANXPOP3](https://learn.microsoft.com/en-us/openspecs/exchange_standards/ms-stanxpop3/) | Exchange Post Office Protocol Version 3 (POP3) Standards | May 20, 2025 |
