"""Send-path measuring harness: shared settings. Not product code.

Everything runs on loopback, high ports, a database under /tmp, outbound mail only to the
harness's own sink. Accounts are @example.invalid; remote recipients are @remote.invalid.
"""

from __future__ import annotations

import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
from pathlib import Path

MiB = 1024 * 1024
LOOPBACK = "127.0.0.1"
#: The checkout whose server is measured, with its own .venv: the one this harness is in, or
#: SEND1_WORKTREE.
WORKTREE = Path(os.environ.get("SEND1_WORKTREE") or Path(__file__).resolve().parents[2])
PYTHON = str(WORKTREE / ".venv/bin/python")
HERE = Path(__file__).resolve().parent

HTTP_PORT = 28443
WEB_PORT = 28444
SMTP_PORT = 28025
MSA_PORT = 28587
SMTPS_PORT = 28465
SINK_PORT = 28026

ALICE = "alice@example.invalid"  # the sender
BOB = "bob@example.invalid"  # a local recipient (and the rule owner)
CAROL = "carol@remote.invalid"  # a remote recipient (relayed to the sink)
DAVE = "dave@remote.invalid"  # where a rule forwards / redirects
EVE = "eve@remote.invalid"  # an outside sender (inbound)
PASSWORD = {ALICE: "send1-alice-pw", BOB: "send1-bob-pw"}

#: The warm-up send before each measured one (one small photo), so the measured send meets a
#: warm server as production's always is: caches built, arenas grown, modules loaded.
WARM_MIB = 0.0625

#: The largest photo; a message of N MiB of attachments carries ceil(N / 5) photos.
PHOTO_MAX = 5 * MiB


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def db(self) -> Path:
        return self.root / "send1.db"

    @property
    def ca(self) -> Path:
        return self.root / "ca.pem"

    @property
    def cert(self) -> Path:
        return self.root / "server-cert.pem"

    @property
    def key(self) -> Path:
        return self.root / "server-key.pem"

    @property
    def dkim_key(self) -> Path:
        return self.root / "dkim.pem"

    @property
    def events(self) -> Path:
        return self.root / "server-events.jsonl"

    @property
    def locks(self) -> Path:
        return self.root / "lockprobe.jsonl"

    @property
    def sink_log(self) -> Path:
        return self.root / "sink.jsonl"

    @property
    def result(self) -> Path:
        return self.root / "client-result.json"

    @property
    def server_log(self) -> Path:
        return self.root / "server.log"


def photo_sizes(attach_mib: float) -> list[int]:
    total = int(attach_mib * MiB)
    if total <= 0:
        return []
    count = -(-total // PHOTO_MAX)
    base, extra = divmod(total, count)
    return [base + (1 if i < extra else 0) for i in range(count)]


def photos(attach_mib: float, seed: int = 1) -> list[bytes]:
    rng = random.Random(seed)
    return [rng.randbytes(n) for n in photo_sizes(attach_mib)]


def build_mime(
    attach_mib: float,
    *,
    sender: str,
    to: list[str],
    cc: list[str] | None = None,
    subject: str,
    text: str = "Photos attached.\n",
    extra: dict[str, str] | None = None,
    seed: int = 1,
    message_id: str | None = None,
) -> bytes:
    """A message like a phone's: Date and Message-ID present, CRLF, the photos as image/jpeg."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = message_id or make_msgid(domain=sender.split("@", 1)[1].rstrip(">"))
    for name, value in (extra or {}).items():
        message[name] = value
    message.set_content(text)
    for number, data in enumerate(photos(attach_mib, seed), start=1):
        message.add_attachment(
            data, maintype="image", subtype="jpeg", filename=f"IMG_{number:04d}.jpg"
        )
    return message.as_bytes(policy=SMTP)
