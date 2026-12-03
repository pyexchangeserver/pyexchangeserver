"""A small SSE-C wrapper around boto3 for the config bundles (Litestream has its own S3 client).

``boto3`` is imported lazily and only here, so everything else (and the tests) works without it; on
the box it lives in ``/usr/local/lib/pyx-ops/venv`` (pinned, hashed: ``requirements-ops.txt``).

Hetzner Object Storage is path-style and rejects the default CRC32 trailing checksums of recent
boto3 releases, hence ``request_checksum_calculation="when_required"``.
"""

from __future__ import annotations

import base64
import binascii
import importlib
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .common import Secrets

REGION = "hel1"


class S3Error(RuntimeError):
    """A bucket operation failed (message carries no secret: only the key name and error code)."""


def ssec_key_bytes(b64: str) -> bytes:
    """The raw 32-byte AES-256 key from the base64 text in ``ssec.key``."""
    try:
        raw = base64.b64decode(b64.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise S3Error("the SSE-C key file is not valid base64") from exc
    if len(raw) != 32:
        raise S3Error(f"the SSE-C key must decode to 32 bytes, got {len(raw)}")
    return raw


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
    last_modified: datetime


#: ``list[ObjectInfo]`` -- spelled once, because inside a class that has a ``list`` METHOD (a bucket
#: does) the name ``list`` in an annotation means the method.
ObjectList = list[ObjectInfo]


class BucketAPI(Protocol):
    """What the jobs need from a bucket (tests pass an in-memory fake)."""

    def put_file(self, key: str, path: Path, metadata: dict[str, str] | None = None) -> None: ...
    def head(self, key: str) -> dict[str, Any] | None: ...
    def get_file(self, key: str, dest: Path) -> int: ...
    def list(self, prefix: str, limit: int | None = None) -> ObjectList: ...
    def delete(self, key: str) -> None: ...
    def readable_without_key(self, key: str) -> bool: ...


class Bucket:
    """Every call carries the SSE-C key, so nothing is ever stored or read unencrypted."""

    def __init__(self, client: Any, bucket: str, key: bytes) -> None:
        self._c = client
        self.name = bucket
        self._ssec = {"SSECustomerAlgorithm": "AES256", "SSECustomerKey": key}

    def _wrap(self, op: str, key: str, exc: Exception) -> S3Error:
        code = ""
        resp = getattr(exc, "response", None)
        if isinstance(resp, dict):
            code = str(resp.get("Error", {}).get("Code", ""))
        return S3Error(f"{op} {key}: {type(exc).__name__} {code}".strip())

    def put_file(self, key: str, path: Path, metadata: dict[str, str] | None = None) -> None:
        try:
            with path.open("rb") as fh:
                self._c.put_object(
                    Bucket=self.name, Key=key, Body=fh, Metadata=metadata or {}, **self._ssec
                )
        except Exception as exc:
            raise self._wrap("put", key, exc) from None

    def head(self, key: str) -> dict[str, Any] | None:
        try:
            return self._c.head_object(Bucket=self.name, Key=key, **self._ssec)
        except Exception as exc:
            resp = getattr(exc, "response", None)
            status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode") if resp else None
            if status == 404:
                return None
            raise self._wrap("head", key, exc) from None

    def get_file(self, key: str, dest: Path) -> int:
        """Download ``key`` to ``dest``; returns the byte count. A new file is created 0600 (it may
        be the secrets bundle or a whole database), and a symlink at ``dest`` is refused, not
        followed."""
        try:
            body = self._c.get_object(Bucket=self.name, Key=key, **self._ssec)["Body"]
            total = 0
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(dest, flags, 0o600), "wb") as fh:
                for chunk in body.iter_chunks(1 << 20):
                    fh.write(chunk)
                    total += len(chunk)
            return total
        except Exception as exc:
            raise self._wrap("get", key, exc) from None

    def list(self, prefix: str, limit: int | None = None) -> ObjectList:
        """Keys under ``prefix`` (all of them, or the first ``limit``)."""
        out: ObjectList = []
        token: str | None = None
        try:
            while True:
                kwargs: dict[str, Any] = {"Bucket": self.name, "Prefix": prefix}
                if limit is not None:
                    kwargs["MaxKeys"] = min(limit - len(out), 1000)
                if token:
                    kwargs["ContinuationToken"] = token
                resp = self._c.list_objects_v2(**kwargs)
                out.extend(
                    ObjectInfo(o["Key"], int(o["Size"]), o["LastModified"])
                    for o in resp.get("Contents", [])
                )
                if (limit is not None and len(out) >= limit) or not resp.get("IsTruncated"):
                    return out
                token = resp.get("NextContinuationToken")
        except Exception as exc:
            raise self._wrap("list", prefix, exc) from None

    def readable_without_key(self, key: str) -> bool:
        """True if the object can be read WITHOUT the SSE-C key -- i.e. it is NOT encrypted.

        A healthy bucket answers a keyless read with an error (400 InvalidArgument), so this is the
        proof that what was uploaded was really encrypted (Litestream silently ignores a mistyped
        config key, so a typo in the SSE settings would otherwise leave backups in the clear
        without any error)."""
        try:
            self._c.head_object(Bucket=self.name, Key=key)
            return True
        except Exception:
            return False

    def delete(self, key: str) -> None:
        try:
            self._c.delete_object(Bucket=self.name, Key=key)
        except Exception as exc:
            raise self._wrap("delete", key, exc) from None


def make_bucket(secrets: Secrets) -> Bucket:
    """A :class:`Bucket` from the root-only env files; raises :class:`S3Error` if anything the
    connection needs is missing (the message names what is missing, never a value)."""
    missing = [
        name
        for name, value in (
            ("LITESTREAM_ACCESS_KEY_ID", secrets.access_key_id),
            ("LITESTREAM_SECRET_ACCESS_KEY", secrets.secret_access_key),
            ("PYX_BACKUP_BUCKET", secrets.bucket),
            ("PYX_BACKUP_ENDPOINT", secrets.endpoint),
            ("ssec.key", secrets.ssec_key_b64),
        )
        if not value
    ]
    if missing:
        raise S3Error("missing backup settings: " + ", ".join(missing))
    key = ssec_key_bytes(secrets.ssec_key_b64)
    try:
        boto3 = importlib.import_module("boto3")
        botocore_config = importlib.import_module("botocore.config")
    except ImportError as exc:
        raise S3Error("boto3 is not installed (run install.sh, or use the pyx-ops venv)") from exc
    client = boto3.client(
        "s3",
        endpoint_url=secrets.endpoint,
        region_name=REGION,
        aws_access_key_id=secrets.access_key_id,
        aws_secret_access_key=secrets.secret_access_key,
        config=botocore_config.Config(
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 4, "mode": "standard"},
            connect_timeout=15,
            read_timeout=60,
        ),
    )
    return Bucket(client, secrets.bucket, key)
