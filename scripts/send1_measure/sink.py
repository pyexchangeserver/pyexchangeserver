"""The outside world: an SMTP server on loopback (STARTTLS) that records each message's size and
arrival time and keeps nothing. Not product code."""

from __future__ import annotations

import json
import signal
import ssl
import sys
import threading
import time

from aiosmtpd.controller import Controller


class Handler:
    def __init__(self, out_path: str) -> None:
        self.out_path = out_path

    async def handle_DATA(self, _server, _session, envelope):  # noqa: N802, ANN001, ANN201
        content = envelope.original_content or envelope.content or b""
        with open(self.out_path, "a", encoding="utf-8") as out:
            out.write(
                json.dumps(
                    {
                        "ev": "received",
                        "t": time.monotonic(),
                        "n": len(content),
                        "from": envelope.mail_from,
                        "rcpt": list(envelope.rcpt_tos),
                        "dkim": b"DKIM-Signature:" in content[:20000],
                        "arc": b"ARC-Seal:" in content[:20000],
                    }
                )
                + "\n"
            )
        return "250 kept nowhere"


def main() -> int:
    port, cert, key, out_path = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    controller = Controller(
        Handler(out_path),
        hostname="127.0.0.1",
        port=port,
        tls_context=context,
        data_size_limit=128 * 1024 * 1024,
    )
    controller.start()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
