"""MinIO/S3 storage client — upload and MD5 deduplication.

MD5 hash = object key, so identical files are stored once.
All blocking boto3 calls are wrapped in asyncio.to_thread.
"""
import asyncio
import hashlib
import logging
import os
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from config import settings

log = logging.getLogger(__name__)

_AUDIO_MIME_MAP = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}


def content_type_for_path(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return _AUDIO_MIME_MAP.get(ext, "audio/mpeg")


@lru_cache(maxsize=1)
def _client():
    scheme = "https" if settings.MINIO_SECURE else "http"
    return boto3.client(
        "s3",
        endpoint_url=f"{scheme}://{settings.MINIO_ENDPOINT}",
        aws_access_key_id=settings.MINIO_ACCESS_KEY,
        aws_secret_access_key=settings.MINIO_SECRET_KEY,
        config=Config(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 3},
        ),
        region_name="us-east-1",
    )


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _exists(key: str) -> bool:
    try:
        _client().head_object(Bucket=settings.MINIO_BUCKET, Key=key)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return False
        raise


def _upload(path: str, key: str) -> None:
    _client().upload_file(
        path, settings.MINIO_BUCKET, key,
        ExtraArgs={"ContentType": content_type_for_path(path)},
    )


def _init_bucket() -> None:
    """Create bucket (idempotent) and set CORS."""
    try:
        _client().create_bucket(Bucket=settings.MINIO_BUCKET)
        log.info("S3 bucket created: %s", settings.MINIO_BUCKET)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code not in ("BucketAlreadyExists", "BucketAlreadyOwnedByYou"):
            log.warning("S3 create_bucket: %s", e)

    try:
        _client().put_bucket_cors(
            Bucket=settings.MINIO_BUCKET,
            CORSConfiguration={
                "CORSRules": [{
                    "AllowedHeaders": ["*"],
                    "AllowedMethods": ["GET", "HEAD"],
                    "AllowedOrigins": ["*"],
                    "MaxAgeSeconds": 3600,
                }]
            },
        )
        log.info("S3 CORS set for bucket %s", settings.MINIO_BUCKET)
    except Exception as e:
        log.warning("S3 CORS setup failed: %s", e)


async def setup() -> None:
    """Initialize bucket + CORS on bot startup."""
    try:
        await asyncio.to_thread(_init_bucket)
    except Exception as e:
        log.warning("S3 setup failed (MinIO may not be ready): %s", e)


async def upload_if_needed(path: str) -> str:
    """MD5-hash file, upload to MinIO if not already stored. Returns object_key."""
    key = await asyncio.to_thread(_md5, path)
    exists = await asyncio.to_thread(_exists, key)
    if not exists:
        await asyncio.to_thread(_upload, path, key)
        log.info("S3 uploaded key=%s", key)
    else:
        log.debug("S3 dedup hit key=%s", key)
    return key
