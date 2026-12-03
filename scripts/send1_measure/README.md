# Send-path measuring harness

Measures what a send costs the server, path by path and size by size: how much memory, how long, and how long
it keeps SQLite's one write lock. It is re-run before and after each change to the send path, so that every change is judged with the
same tool.

It is not product code and not part of the test suite (pytest collects `tests/` only). The suite's own lock
probe is `tests/support/write_lock_probe.py`; `server_probe.py` and `lockprobe.py` here are the measuring ones.

## What it measures

For each scenario and message size, one run against a throwaway instance of the real server
(`python -m pyexchangeserver`: TLS, DKIM, SRS, inbound auth and the web UI on; rspamd off). The client drives
the path as the real client does. A warm-up send (one 64 KiB photo) comes first, so that the measured send
meets a warm server. For each window it records:

- the server's peak resident memory above its level at the start (`VmHWM`, reset before the window), and the
  peak of the server's cgroup scope (`cgroup_peak` in `runs.jsonl`);
- the reply time, and the time until the relayed copy reaches the sink;
- the longest hold of the write lock by the send (`BEGIN IMMEDIATE` until the commit returns), and where in
  the server it was taken;
- the longest wait of a second writer (`lockprobe.py` asks for the lock every 20 ms), and how many waits
  passed 5 s, the server's own busy timeout;
- the whole-message parses, serializations and attachment decodes, with the call site of each;
- the bytes written to the database, the WAL's growth, and the server's CPU time. The bytes are the blobs the
  server hands the database: a bound value of 64 KiB or more (`INSERT`, `UPDATE`), a blob written with incremental
  blob I/O (`blobio.write_blob`) and a blob copied inside SQLite (`blobio.copy_blob`, a CopyItem), each attributed
  to the table it went to (`blob_write_by_table_mib` in `summary.jsonl`, the `into` text of `analyze.py`):
  `item`, `attachment`, `outbound_message` and, in the code that has the blob store, `blob_data`, the shared store's. A zeroed
  page, which `secure_delete` writes when a row is freed, is no blob any caller wrote: it is in the WAL's growth;
- the large-send slots: how many large messages were inside their slots at once, how many waited for a slot
  (`slot` events from `smtp.submission._SlotKeeper`; see "Two sends at once" below).

Scenarios (`SCENARIOS` in `client.py`): `eas_sendmail`, `eas_smartreply`, `eas_smartforward`,
`ews_createitem_mac` (the Mac's CreateItem pair), `ews_senditem` (a stored draft), `web_send` (the compose
page's upload and Send), `smtp_msa` (submission on 587), `smtp_auth25` (SMTP AUTH on port 25, the scanner),
`rule_forward` and `rule_redirect` (an inbound message and a rule action that sends), `inbound` (delivery with
no rule), `eas_concurrent` (two phones at once: a large send, and a small one with a FolderSync) and
`eas_two_large` (two phones send the same large message at once, the second a second after the first), and
three that send nothing and measure what the store does with a message that is
already stored: `ews_copyitem` (an EWS CopyItem of a stored message into Sent Items), `ews_flag` (an UpdateItem
that flags it, the `send` window, and one that marks it read, the `readmark` window) and `delete_message` (a
message that Alice's and Bob's mailboxes both hold: Alice's EWS HardDelete of hers, the `send` window, then Bob's
of the last copy, the `last-copy` window). A size is MiB of photos, in photos of at most 5 MiB each.

## How to run

Use the worktree's own interpreter (`uv sync` makes `.venv`), and put the output directory under `/tmp`, never
in the repository. Every command runs in a capped scope.

    cd <a worktree of the newer commit>/scripts/send1_measure
    PY=<that worktree>/.venv/bin/python
    OUT=/tmp/send1-measure-$(date +%Y%m%d-%H%M)

    systemd-run --user --scope --quiet -p MemoryMax=400M -p MemorySwapMax=0 -- \
        $PY run.py $OUT eas_sendmail:1,10,25,45 ews_createitem_mac:10
    systemd-run --user --scope --quiet -p MemoryMax=400M -p MemorySwapMax=0 -- $PY analyze.py $OUT
    systemd-run --user --scope --quiet -p MemoryMax=400M -p MemorySwapMax=0 -- $PY tables.py $OUT/summary.jsonl

`run.py` takes `<scenario>:<MiB>[,<MiB>...]` once per scenario. `analyze.py` writes `$OUT/summary.jsonl` and
prints one table; `tables.py` prints the same numbers as markdown tables for the plan.

A quick check that it still works takes about 15 s: `run.py $OUT eas_sendmail:1`, then `analyze.py $OUT`. It
must print a `send` row without `ERROR`. Run one `run.py` at a time. The ports are fixed, on `127.0.0.1` only,
and nothing else may be listening on them: 28443 (EAS, EWS), 28444 (web), 28025 (SMTP), 28587 (submission),
28465 (SMTPS) and 28026 (the sink).

`analyze.py` prints, per window: `att` (MiB of photos), `mime` (the largest message parsed, MiB), `peak` and
`xMIME` (the server's peak above its starting level, in MiB and as a multiple of the message), `reply` and
`relay` (seconds), `hold` (the longest write-lock hold, s), `wait` and `>5s` (the second writer's longest wait,
and how many of its waits passed 5 s), `parse` and `ser` (whole-message parses and serializations), `blobs`
(MiB written to the database as blobs), `wal` (MiB the WAL file grew in the window: for one transaction the bytes
it wrote, zeroed pages included, while the file is growing; a file that an earlier window grew and a checkpoint
emptied is written over without growing, and the window shows `0.0`, as the delete of the last copy in
`delete_message` does), `cpu` (s), `slots` (the most large messages inside their slots at
once / the slots taken / the takes that waited: `2/2/0`), `peak in` (the pipeline step the peak fell in) and,
after the semicolon, `into`: the blobs by table (`item 123.2, attachment 90.0, outbound_message 61.6`).
Under the table it prints the run's notes: a switch that was on, and the steps the code does not have.

The server runs under the caps of `SEND1_SERVER_CAP` (default `2500M`), `SEND1_SERVER_SWAP` (default `0`) and
`SEND1_SERVER_HIGH` (`MemoryHigh`, default none). With `2G`, `512M` and `1536M` it runs under the live unit's
caps.
It runs with glibc's default allocator settings, as the service does. `SEND1_SERVER_MALLOC` sets
`MALLOC_MMAP_THRESHOLD_` for the server to a number of bytes (131072 was measured); empty, the
default, leaves it unset.
It measures the server of the checkout it is in, with that checkout's `.venv`; `SEND1_WORKTREE` names
another. Measure a checkout at a fixed commit (a gate worktree), never one that an agent is editing.
`SEND1_PROBE_BLOBIO=0` makes the server bind every blob to its INSERT, as before incremental blob I/O, with no other
change (an A/B switch); the probe counts the blobs that incremental blob I/O writes as it counts bound ones.
`SEND1_PROBE_TRIM=0` makes the allocator trim (`malloc_trim`, `pyexchangeserver/memtrim.py`)
a no-op, with no other change (an A/B switch). The trim runs `TRIM_DELAY` (`smtp/submission.py`, 1 s) after
the last large send's slot went back, in a thread named `malloc-trim`. Each trim the probe lets through is
recorded as a `trim` event, and `analyze.py` counts them per window in `summary.jsonl`: `trims` (those
inside the window), `trim_s` (the time spent in `malloc_trim`), `trim_released_mib` (the resident memory it
gave back) and `trim_margin_s` (for each trim, how long before the window's end it started; negative: the
window had ended, and the trim is in none of the window's numbers). `after_mib` is the server's resident
memory at the end of the window above its level at the start.
`SEND1_PROBE_SET` sets module constants in the server before it starts, as `module.NAME=value` items separated
by commas or spaces. A small-size run lowers the sizes from which a message is large or huge and the front
door's threshold with it (below). A name the code does not have is noted and left alone.

The steps timed (`call` events) are `_STEPS` in `server_probe.py`, which both codes of an A/B must have, and
`_OPTIONAL_STEPS` / `_OPTIONAL_METHODS`, the phases the newer send path added (the web's upload and removal in three steps,
the load steps of a draft, the composing of a rule's send after the delivery's commit, SMTP's DATA stage, the
header edit, the redirect's ARC seal). A step the code does not have is skipped, and noted under the table as
`steps not in this code`.

A scenario and the probe must run on the older code as well (the A/B of a change is made against it:
`SEND1_WORKTREE` names a checkout of the older code). What older code lacks is guarded:
`server_probe.py` hooks `store.blobio` and its `write_blob` and `copy_blob` only where the module and the functions
exist, and a step only where its function does; the scenarios ask for requests every version of the server
answers (FindItem, CopyItem, UpdateItem, DeleteItem) and `seed.py` stores through `delivery.deliver`.

## Two sends at once

`eas_two_large` sends the same large message from two phones, the second a second after the first, with the
relay running: the spec's "two of the largest sends and the relay at once" (section 5). Whether the two were
inside at once, or one after the other, is read from the `slots` column of `analyze.py` and `tables.py` (and
`slots_max`, `slot_sizes_mib`, `slot_waits`, `slot_wait_max_s` and `slot_without` in `summary.jsonl`):

- `2/2/0`, with two sizes of 16 MiB or more in `slot_sizes_mib`: both were inside their slots together and
  neither waited. The request of the second phone was not held at the front door either (`server.log` has no
  `waits for the front-door turn` line) and no send waited for a slot (no `waits for a large-send slot` line).
  The `slot` events in `server-events.jsonl` give the overlap: the second `take` comes before the first `give`.
- `1/2/0` with a `waits for the front-door turn` line in `server.log`: the second request was held at the door
  until the first was answered (the newer code with one turn), so the two were never inside together.
- `1/2/1` with a `waits for a large-send slot` line: both bodies were read, and the second waited for the first
  one's slot (the older code with a huge message running alone; any run with the slots all taken).

A small-size demonstration needs the sizes of the door and of the slots lowered so that a few MiB are huge, and
the server's own cap lowered with them. 8 MiB of photos (an 11 MiB message) keeps the first send inside its
slot well past the second phone's start, a second later (3 MiB overlapped by 0.08 s on the loaded box):

    env SEND1_SERVER_CAP=800M SEND1_PROBE_SET=pyexchangeserver.httpguard.HUGE_REQUEST_BYTES=2097152,pyexchangeserver.smtp.submission.HUGE_SEND_BYTES=2097152 \
        systemd-run --user --scope --quiet -p MemoryMax=400M -p MemorySwapMax=0 -- $PY run.py $OUT eas_two_large:8

That reads `2/2/0` on the newer code. Add `pyexchangeserver.httpguard.HUGE_REQUESTS_AT_ONCE=1` to
`SEND1_PROBE_SET` for the contrast: `1/2/0`, with the second request held at the door.

## Safe by construction

- **Every process runs in a capped scope.** The box is shared with other tenants and the live service, and an
  out-of-memory kill takes the whole session down. `run.py` itself is started under `systemd-run` as above (its
  scope also holds `lockprobe.py`, a few MB), and it starts the seeder (2500M), the sink (800M), the server
  (`SEND1_SERVER_CAP`) and the client (1500M) each in a scope of its own, with no swap. A send that needs more
  is killed in its scope and recorded in the run, never the session. Run `analyze.py` and `tables.py` in a
  scope too.
- **Each run's scratch database is deleted when the run ends,** with its `-wal` and `-shm`, whether the send
  worked or not, because the disk is shared with the live service and a scratch database can reach hundreds of
  MB. `cleaner.sh <out dir> <log>` is a safety net for a long matrix started in the background as
  `(run.py ...; echo exit=$?) > <log> 2>&1 &`: it deletes the databases of finished runs, keeping the newest
  run's, until the log shows `exit=`.
- **It never touches the live server or a real database.** The server it starts is a new process with an
  empty environment (`env -i`) plus the settings `run.py` gives it: loopback ports, a database inside the run's
  directory, a certificate and DKIM key made for the run, and `HOME` there too. The accounts are
  `@example.invalid`, the remote recipients `@remote.invalid`, and every outbound message goes to the harness's
  own sink, which keeps nothing. The code measured is the checkout whose `.venv` `common.PYTHON` names.
- A run's directory, `<out dir>/<scenario>-<MiB>/`, is emptied when the run starts. It then holds the run's
  certificate and DKIM key and its logs: `client-result.json` (the windows), `server-events.jsonl` (the
  server's hooks), `lockprobe.jsonl`, `sink.jsonl` and `server.log`. `<out dir>/runs.jsonl` has one record per
  run.

## Files

| File | What it is |
|---|---|
| `run.py` | Runs the matrix: for each scenario and size, a fresh run of everything below. |
| `seed.py` | Makes the scratch database: two accounts, and what the scenario needs stored already. |
| `server_probe.py` | Starts the real server with the measuring hooks (memory, parses, serializations, decodes, transactions). |
| `lockprobe.py` | A second writer that asks for the write lock every 20 ms and records its waits. |
| `sink.py` | The outside world: an SMTP server that records each message's size and keeps nothing. |
| `client.py` | Drives one scenario against the server, and reads the server's memory and CPU from `/proc`. |
| `common.py` | The ports, the accounts and the message builder. |
| `analyze.py`, `tables.py` | Turn the runs into `summary.jsonl`, a table and markdown tables. |
| `cleaner.sh` | Deletes finished runs' scratch databases while a matrix runs. |

The scripts import each other by bare name, and `run.py` starts them by their path. `ruff` and `ty` check them
with the rest of the project.
