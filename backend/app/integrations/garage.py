from __future__ import annotations

import logging
from dataclasses import dataclass

from app.core.config import Settings

logger = logging.getLogger("tax_planning_ops.garage")


class StorageNotConfiguredError(RuntimeError):
    """Garage object storage has no credentials and the dev opt-out
    (TPO_ALLOW_NO_STORAGE) is off: the upload cannot be stored, so fail loud
    instead of pretending the bytes went somewhere (TPO-SILENT-7)."""


_NO_STORAGE_WARNED = False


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

    client = boto3.client(
        "s3",
        endpoint_url=settings.GARAGE_ENDPOINT,
        aws_access_key_id=settings.GARAGE_ACCESS_KEY,
        aws_secret_access_key=settings.GARAGE_SECRET_KEY,
        region_name="us-east-1",
    )
    client.put_object(
        Bucket=settings.GARAGE_BUCKET,
        Key=key,
        Body=data,
        ContentType=content_type,
        ServerSideEncryption="AES256",
    )
    return StoredBlob(key=key, encrypted=True)
