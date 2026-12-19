# Checking an Exchange response against the schema

If an iPhone or Mac ignores a reply, check the shape of the XML. For example, moving
`OofSettings` from the EWS messages namespace (`m:`) to the types namespace (`t:`) fixed
a response that looked right at first glance. The schema also catches fields in the wrong order.

[The pytest setup](../conftest.py) installs the [validator](../support/schema_validation.py)
as middleware on the EAS and EWS apps built by tests. A new violation fails the test at
teardown. Read the reported element path, then look for the code building that part of the reply.

## Investigate a failure

Run the affected test from the repository root. To include known violations in a diagnostic
report, use a fresh file. The validator appends one JSON object per violation.

```bash
report_dir=$(mktemp -d)
PYEXCHANGE_SCHEMA_REPORT="$report_dir/violations.jsonl" uv run pytest tests/ews/test_ews_folders.py
```

If nothing violates a schema, the report file may never be created. The pytest summary gives
the number of responses checked. To exercise the validator itself, run
`uv run pytest tests/harness/test_schema_validation.py`.

| Response | What gets checked |
|---|---|
| EWS HTTP 200 | The SOAP header and body children, including captured chunks from a stream. |
| EAS HTTP 200 with a body | WBXML decoded to XML, plus binary fields that must use WBXML `OPAQUE`. |
| Empty EAS success, such as `SendMail` | Counted separately as empty. |
| Other HTTP status or a stream with no captured body | Skipped. These counts don't establish schema coverage. |

**A new violation belongs in the server fix.** Leave the XSDs unchanged.
[Known violations](known_violations.py) document existing exceptions, the reason for each one and
the change that will remove it. Delete the entry with that fix. Only tests that deliberately
provoke invalid responses use `@pytest.mark.no_schema_validation`.

### Where the schemas need help

- EAS declares `email2:ConversationId` and `ConversationIndex` as `xs:string`. The
  `check_eas_opaque` check uses a separate list of binary fields plus any declared as
  `xs:base64Binary` (none in this set).
- For an EWS operation without a schema, only its SOAP header can be checked. See
  `EWS_OPERATIONS_WITHOUT_SCHEMA`. For the typed `ErrorInvalidRequest` reply to an
  unimplemented operation, `ews_without_schema` identifies the expected batch form or
  bare `ResponseMessageType`.

## Where the files came from

### Microsoft Interop test suites

The [EAS](eas/) and [EWS](ews/) directories contain byte-for-byte copies from
[OfficeDev/Interop-TestSuites at fe87ed3](https://github.com/OfficeDev/Interop-TestSuites/tree/fe87ed3).
The upstream [MIT licence](LICENSE-Interop-TestSuites.txt) is included verbatim.
Copyright (c) 2015 Office.

| Directory | Upstream path | Schemas |
|---|---|---:|
| `ews/` | `ExchangeWebServices/Source/Common/SchemaValidation/` | 55 |
| `eas/` | `ExchangeActiveSync/Source/Common/ActiveSyncClient/SchemaValidation/` | 41 |

The 56th file in the upstream EWS directory is `SchemaValidation.cs`, which describes how
Microsoft assembles the schemas. We don't ship that file here.

### Additional EWS specifications

The Interop set omits four protocols used by this server. [ews-spec](ews-spec/) contains
the `-messages.xsd` and `-types.xsd` pair from Appendix B, “Full XML Schema”, of each
[specification](../../docs/protocol-specs.md#exchange-web-services) dated May 20, 2025.
The extraction removed PDF page numbers and running headers and kept the schema content intact.

| File prefix | What it checks |
|---|---|
| `MS-OXWAVLS` | Free/busy information (`GetUserAvailability`) |
| `MS-OXWOOF` | Out of Office (`GetUserOofSettings` and `SetUserOofSettings`) |
| `MS-OXWSRULES` | Inbox rules (`GetInboxRules` and `UpdateInboxRules`) |
| `MS-OXWCONFIG` | Service configuration (`GetServiceConfiguration`) |

The classification and policy-nudge schemas in MS-OXWCONFIG are only reached through
`xs:any` for this operation, so we leave them out.

## How the validator combines the files

Microsoft's validators build a .NET `XmlSchemaSet` for each protocol. Files with the same
`targetNamespace` contribute to a single namespace. For example, six EAS files define
`FolderHierarchy`. The WBXML code pages map to plain namespace names such as `AirSync`,
`Email2` and `FolderHierarchy` as specified in MS-ASWBXML.

The Python validator reproduces this with `lxml` and libxml2. It groups files by namespace,
removes `xs:include` and strips `schemaLocation` from imports, then compiles one schema per
protocol. Both EWS directories contribute to the same set. libxml2 requires an explicit
`xs:import` for each referenced namespace, so the validator adds missing imports in memory.

To refresh the upstream set, copy the originals from the chosen revision, update its commit
and licence details here and run the [full suite](../../docs/testing.md#running-the-full-suite).
Check new failures against the specification and the client's actual requests.
