"""Where files live: local folders (default, tests) or Cloudflare R2 through its S3 API (FILE_STORE=r2).
Two areas: "store" (original files, tenant/sha256.ext) and "cache" (parsed documents, sha256-parser-version.json).
Keys are built from validated identifiers only (tenant ids, sha256, parser names): never from user text."""

import os
from functools import lru_cache
from pathlib import Path

AREAS = ("store", "cache")


def _root(settings, area: str) -> Path:
    return Path(settings.store_root if area == "store" else settings.cache_dir).resolve()


@lru_cache(maxsize=4)
def _s3(account: str, key_id: str, secret: str):
    import boto3
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=f"https://{account}.r2.cloudflarestorage.com", aws_access_key_id=key_id,
                        aws_secret_access_key=secret, region_name="auto",
                        config=Config(connect_timeout=5, read_timeout=30, retries={"max_attempts": 3}))


def _r2(settings):
    if not (settings.r2_account_id and settings.r2_bucket and settings.r2_access_key_id and settings.r2_secret_access_key):
        raise RuntimeError("FILE_STORE=r2 needs R2_ACCOUNT_ID, R2_BUCKET, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY in .env")
    return _s3(settings.r2_account_id, settings.r2_access_key_id.get_secret_value(),
               settings.r2_secret_access_key.get_secret_value())


def put(settings, area: str, rel: str, data: bytes) -> None:
    assert area in AREAS
    if settings.file_store == "r2":
        _r2(settings).put_object(Bucket=settings.r2_bucket, Key=f"{area}/{rel}", Body=data)
        return
    path = _root(settings, area) / rel
    if path.exists():
        return  # content-addressed: same name, same bytes
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def get(settings, area: str, rel: str) -> bytes | None:
    """The bytes, or None when there is no such file."""
    assert area in AREAS
    if settings.file_store == "r2":
        from botocore.exceptions import ClientError

        try:
            return _r2(settings).get_object(Bucket=settings.r2_bucket, Key=f"{area}/{rel}")["Body"].read()
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
    root = _root(settings, area)
    path = (root / rel).resolve()
    return path.read_bytes() if path.is_relative_to(root) and path.is_file() else None
