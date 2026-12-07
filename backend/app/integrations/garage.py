from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from botocore.config import Config

from app.core.config import Settings

logger = logging.getLogger("tax_planning_ops.garage")


class StorageNotConfiguredError(RuntimeError):
    """Garage object storage has no credentials and the dev opt-out
    (TPO_ALLOW_NO_STORAGE) is off: the upload cannot be stored, so fail loud
    instead of pretending the bytes went somewhere (TPO-SILENT-7)."""


_NO_STORAGE_WARNED = False

# TPO-LR-C: the boto3 call is synchronous and used to run with botocore's
# default (effectively unbounded on a stalled socket) timeouts, ON the event
# loop, from the 1040 upload and the plan-PDF paths. Bound it: a stalled
# Garage now FAILS in a bounded time instead of hanging forever, and the
# call runs off the event loop (to_thread below), so other requests keep
# being served either way.
# TPO-LR r2-C: the real worst case, stated honestly — per attempt up to
# connect_timeout + read_timeout = 35 s, across max_attempts=3 attempts plus
# botocore standard-mode backoff between them: roughly 2 minutes before the
# request fails. That is bounded (the old code was not) and off the loop;
# tightening it further is a tuning call, not a correctness fix.
_S3_CONNECT_TIMEOUT_SECONDS = 5
_S3_READ_TIMEOUT_SECONDS = 30
_S3_MAX_RETRIES = 3


def _s3_config() -> Config:
    return Config(
        connect_timeout=_S3_CONNECT_TIMEOUT_SECONDS,
        read_timeout=_S3_READ_TIMEOUT_SECONDS,
        retries={"max_attempts": _S3_MAX_RETRIES, "mode": "standard"},
    )


@dataclass(frozen=True)
class StoredBlob:
    key: str
    encrypted: bool


async def put_object(
    *,
    key: str,
    data: bytes,
    content_type: str,
    settings: Settings,
) -> StoredBlob:
    global _NO_STORAGE_WARNED
    if not settings.GARAGE_ACCESS_KEY or not settings.GARAGE_SECRET_KEY:
        if not settings.TPO_ALLOW_NO_STORAGE:
            raise StorageNotConfiguredError(
                "Garage object storage is not configured: "
                "set GARAGE_ACCESS_KEY and GARAGE_SECRET_KEY "
                "(or set TPO_ALLOW_NO_STORAGE=true in development)"
            )
        # Dev opt-out: keep the old no-op behaviour, but say it ONCE per
        # process instead of staying silent on every upload.
        if not _NO_STORAGE_WARNED:
            _NO_STORAGE_WARNED = True
            logger.warning(
                "TPO_ALLOW_NO_STORAGE=true: uploads are NOT stored in object "
                "storage (no Garage credentials). Development only."
            )
        return StoredBlob(key=key, encrypted=False)
    import boto3

    def _put_sync() -> None:
        client = boto3.client(
            "s3",
            endpoint_url=settings.GARAGE_ENDPOINT,
            aws_access_key_id=settings.GARAGE_ACCESS_KEY,
            aws_secret_access_key=settings.GARAGE_SECRET_KEY,
            region_name="us-east-1",
            config=_s3_config(),
        )
        client.put_object(
            Bucket=settings.GARAGE_BUCKET,
            Key=key,
            Body=data,
            ContentType=content_type,
            ServerSideEncryption="AES256",
        )

    # TPO-LR-C: boto3 has no async client; keep the event loop free by running
    # the blocking call in a worker thread (the timeouts above bound it).
    await asyncio.to_thread(_put_sync)
    return StoredBlob(key=key, encrypted=True)
