"""tests/adminops/fake_acme.py as a REAL process: an ACME server on a loopback port.

    python fake_acme_process.py PORT CHALLENGE_BASE CA_PEM_OUT

``CHALLENGE_BASE`` is where "port 80" of the server being tested is (``http://127.0.0.1:<port>``);
the test CA's certificate is written to ``CA_PEM_OUT`` so a client can verify what it issues.
Prints ``READY`` when it listens. Stops on SIGTERM.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

from aiohttp import web
from cryptography.hazmat.primitives import serialization

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adminops.fake_acme import FakeAcme  # noqa: E402


async def main(port: int, challenge_base: str, ca_out: Path) -> None:
    acme = FakeAcme(challenge_base)
    acme.base = f"http://127.0.0.1:{port}"
    acme.processing_polls = 0
    ca_out.write_bytes(acme.ca_cert.public_bytes(serialization.Encoding.PEM))
    runner = web.AppRunner(acme.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    print("READY", flush=True)
    await stop.wait()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3])))
