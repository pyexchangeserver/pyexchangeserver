"""Another writer, as inbound delivery or a phone's sync would be: how long it waits for the lock.

Every 20 ms it asks for the database's write lock (``BEGIN IMMEDIATE``) and gives it back at once
(``COMMIT``, nothing written), with a busy timeout of ten minutes, and records every wait over
20 ms. A wait over 5 s is one the server's own writers (``busy_timeout=5000``) would have failed.
Not product code; the database is the harness's scratch one.
"""

from __future__ import annotations

import json
import signal
import sqlite3
import sys
import time


def main() -> int:
    database, out_path = sys.argv[1], sys.argv[2]
    running = True

    def stop(_signum, _frame):  # noqa: ANN001, ANN202
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    connection = sqlite3.connect(database, timeout=600, isolation_level=None)
    with open(out_path, "a", encoding="utf-8", buffering=1) as out:
        out.write(json.dumps({"ev": "start", "t": time.monotonic()}) + "\n")
        while running:
            asked = time.monotonic()
            connection.execute("BEGIN IMMEDIATE")
            got = time.monotonic()
            connection.execute("COMMIT")
            if got - asked > 0.02:
                out.write(json.dumps({"ev": "wait", "t": asked, "wait": got - asked}) + "\n")
            time.sleep(0.02)
        out.write(json.dumps({"ev": "stop", "t": time.monotonic()}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
