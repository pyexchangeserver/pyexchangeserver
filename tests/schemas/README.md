# Vendored Microsoft protocol schemas

The XSDs in `ews/` and `eas/` are **unmodified copies** of the schema files Microsoft ships in its
protocol test suites, used here (by `tests/support/schema_validation.py`) to validate every EAS and EWS
response the pyexchangeserver test suite produces.

- **Source:** <https://github.com/OfficeDev/Interop-TestSuites> at commit `fe87ed3`
  ("Merge pull request #102 from xian-rong/master").
- **License:** MIT, Copyright (c) 2015 Office. The full text is `LICENSE-Interop-TestSuites.txt`
  (taken verbatim from the repository's `LICENSE` at that commit).
- **Contents:**

  | Directory | Upstream path | Files |
  |---|---|---|
  | `ews/` | `ExchangeWebServices/Source/Common/SchemaValidation/` | 55 `MS-OXWS*.xsd` ([MS-OXWS*] messages + types) |
  | `eas/` | `ExchangeActiveSync/Source/Common/ActiveSyncClient/SchemaValidation/` | 41 ActiveSync `.xsd` ([MS-ASCMD] and the per-class [MS-AS*] schemas) |

  (Upstream counts "56" for EWS because the directory also holds `SchemaValidation.cs`, which is not
  vendored; it is only read to see how Microsoft composes the schema set.)
- **Byte-identical:** every file matches `git show fe87ed3:<path>` exactly. Do not edit them; a schema
  that disagrees with what a real client accepts is handled in
  `known_violations.py`, not by patching the XSD.

## `ews-spec/`: schemas Microsoft's validation suite does not ship

Microsoft's EWS validation set stops at the 55 files above. Four protocols the server implements
are not among them, so their responses were never schema-checked (and the first thing the check
found was an `m:OofSettings` that has to be `t:OofSettings`, a rules answer in the wrong order and
a service-configuration envelope no client could read). Their schemas are in the specifications
themselves (Appendix B, "Full XML Schema"), and `ews-spec/` holds them:

| File | Specification |
|---|---|
| `MS-OXWAVLS-messages.xsd`, `MS-OXWAVLS-types.xsd` | [MS-OXWAVLS] Availability Web Service (GetUserAvailability) |
| `MS-OXWOOF-messages.xsd`, `MS-OXWOOF-types.xsd` | [MS-OXWOOF] Out of Office Web Service (Get/SetUserOofSettings) |
| `MS-OXWSRULES-messages.xsd`, `MS-OXWSRULES-types.xsd` | [MS-OXWSRULES] Inbox Rules Web Service (Get/UpdateInboxRules) |
| `MS-OXWCONFIG-messages.xsd`, `MS-OXWCONFIG-types.xsd` | [MS-OXWCONFIG] Web Service Configuration (GetServiceConfiguration) |

- **Source:** the May 20, 2025 release of each specification (the `.pdf` Appendix B). The text was
  taken from the PDF and the page furniture (page numbers, running headers) removed; the schema
  content is unchanged, and the files are parsed and composed exactly like the ones in `ews/`
  (the harness composes both directories into one schema set).
- Only the schemas the four protocols' operations need are here: [MS-OXWCONFIG]'s appendix also
  carries the classification rule package and policy-nudge schemas, which `GetServiceConfiguration`
  reaches only through `xs:any`, so they are left out.
- They were extracted separately from `ews/` on purpose, so that directory stays byte-identical to
  the upstream commit named above.

## How Microsoft composes the schema set

Both upstream `SchemaValidation.cs` files build **one** .NET `XmlSchemaSet` containing *every* schema,
keyed by `targetNamespace`, and validate each response against that whole set:

- **EWS:** the 55 files are listed explicitly; each file has its `xs:include` elements removed and the
  `schemaLocation` attribute stripped from its `xs:import`s, then it is added to the set under its
  target namespace. The SOAP `Header` and `Body` children are validated separately.
- **EAS:** the 41 files are all added; ActiveSync responses are decoded from WBXML to XML (code page
  *N* becomes the namespace named by [MS-ASWBXML], e.g. `AirSync`, `Email2`, `FolderHierarchy` —
  these are **plain names, not URIs**, and they equal the `targetNamespace` of the matching XSD) and
  validated against the same set. Several XSDs share one namespace (`FolderHierarchy` has six), and the
  set simply merges them.

`tests/support/schema_validation.py` mirrors that composition for libxml2 (via `lxml`): it applies the same
include/import stripping, groups files by target namespace, and builds one compiled `XMLSchema` per
protocol. libxml2 additionally insists that a document declare an `xs:import` for every namespace it
references (the EAS XSDs declare none, relying on .NET's schema-set behaviour), so the composer injects
namespace-only imports in memory; the files on disk are never modified.

## Refreshing

Re-copy from a newer commit of the upstream repository, update the commit above, and run the full
test suite: new violations either get fixed in the server or recorded (with the server change that
removes them) in `known_violations.py`.

## How the suite uses them

`tests/support/schema_validation.py` holds the validators and `tests/conftest.py` installs them as an aiohttp
middleware on every EAS/EWS app a test builds, so **every response is validated without editing the
tests**; the session summary prints how many were checked.

- A violation fails the test at teardown, listing the offending element paths.
- `@pytest.mark.no_schema_validation` opts a test out (it deliberately provokes invalid shapes).
- `known_violations.py` records violations that cannot be fixed safely yet, each with a reason and the
  server change that removes it; that change deletes the entry. A new regression must be fixed, not
  listed.
- `PYEXCHANGE_SCHEMA_REPORT=/path/report.jsonl uv run pytest` appends every violation (including the
  known ones) as JSONL, for triage.
- An EWS operation that no schema in either directory covers gets its SOAP header checked only; see
  `EWS_OPERATIONS_WITHOUT_SCHEMA` (empty once every implemented operation has a schema). The typed
  `ErrorInvalidRequest` answer of an operation the server does NOT implement has no schema of its
  own and is validated as the shape it must have (a batch answer, or a bare `ResponseMessageType`
  for the operations whose response element is the message itself); see `ews_without_schema`.
- The EAS XSDs type `email2:ConversationId`/`ConversationIndex` as `xs:string`, so the "binary must be
  WBXML OPAQUE" check (`check_eas_opaque`) uses a curated list plus any `xs:base64Binary` element the
  XSDs declare (none today).
