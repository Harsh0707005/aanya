"""Content-addressed image byte storage — S3 or local filesystem.

Same interface either way so the runner is offline-testable. Key layout:

    <prefix><sha256[0:2]>/<sha256[2:4]>/<sha256>.<ext>

Object metadata never carries a run id — the object is shared across runs;
provenance lives in ``image_harvest.occurrences``.
"""

from __future__ import annotations

import os
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from .hashing import ImageIdentity, identify


def s3_key_for(sha256: str, ext: str, prefix: str | None = None) -> str:
    p = prefix if prefix is not None else os.environ.get("IMAGE_HARVEST_S3_PREFIX", "images/")
    if p and not p.endswith("/"):
        p = p + "/"
    sha = sha256.lower()
    return f"{p}{sha[0:2]}/{sha[2:4]}/{sha}.{ext.lstrip('.')}"


class Storage(ABC):
    """Bytes sink shared by the S3 and local backends."""

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def get(self, key: str) -> Optional[bytes]:
        """Return object bytes or None if missing."""

    @abstractmethod
    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        """Store bytes. Callers must not put a run id in ``metadata``."""

    @abstractmethod
    def presign(self, key: str, expires_seconds: int = 900) -> str:
        """Return a URL a human can open (file:// for local)."""

    @abstractmethod
    def describe(self) -> str:
        """Short label for reports ('s3://bucket/prefix' or 'local:/path')."""


class LocalStorage(Storage):
    def __init__(self, root: str | Path | None = None):
        if root is None:
            root = os.environ.get("IMAGE_HARVEST_LOCAL_DIR") or os.path.join(
                tempfile.gettempdir(), "aanya_image_harvest"
            )
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        # Key may contain prefix with slashes — keep them under root.
        return self.root / key

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def get(self, key: str) -> Optional[bytes]:
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic-ish write so a crash mid-write doesn't leave a half object
        # that ``exists`` would then short-circuit forever.
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        # content_type / metadata are S3 concerns; for local we ignore them
        # (identity is the key). Kept in the signature for interface parity.

    def presign(self, key: str, expires_seconds: int = 900) -> str:
        return self._path(key).resolve().as_uri()

    def describe(self) -> str:
        return f"local:{self.root}"


class S3Storage(Storage):
    def __init__(
        self,
        bucket: str | None = None,
        *,
        prefix: str | None = None,
        client=None,
        region: str | None = None,
    ):
        self.bucket = bucket or os.environ.get("IMAGE_HARVEST_S3_BUCKET") or ""
        if not self.bucket:
            raise ValueError("IMAGE_HARVEST_S3_BUCKET is not set")
        self.prefix = (
            prefix
            if prefix is not None
            else os.environ.get("IMAGE_HARVEST_S3_PREFIX", "images/")
        )
        self.region = region or os.environ.get("IMAGE_HARVEST_REGION", "ap-south-1")
        self._client = client

    def _get_client(self):
        if self._client is not None:
            return self._client
        # Import lazily so hermetic tests that never touch S3 don't pay for
        # aws_integration / boto3 resolution at import time.
        from orchestrator.tools.aws_integration import resolve_session

        account = os.environ.get("IMAGE_HARVEST_AWS_ACCOUNT") or None
        profile = os.environ.get("IMAGE_HARVEST_AWS_PROFILE") or None
        session, _label, region = resolve_session(
            account_name=account,
            profile_name=profile,
            region=self.region,
        )
        if region:
            self.region = region
        self._client = session.client("s3", region_name=self.region)
        return self._client

    def exists(self, key: str) -> bool:
        client = self._get_client()
        try:
            client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception as exc:
            # botocore ClientError 404 — anything else re-raises so callers see it.
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            # Some stubs raise differently; treat 404-ish messages as miss.
            msg = str(exc).lower()
            if "404" in msg or "not found" in msg or "nosuchkey" in msg:
                return False
            raise

    def get(self, key: str) -> Optional[bytes]:
        client = self._get_client()
        try:
            resp = client.get_object(Bucket=self.bucket, Key=key)
            body = resp.get("Body")
            if body is None:
                return None
            return body.read()
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                return None
            msg = str(exc).lower()
            if "404" in msg or "not found" in msg or "nosuchkey" in msg:
                return None
            raise

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        # Never put a run id in object metadata — the object is shared.
        meta = {k: v for k, v in (metadata or {}).items() if k.lower() != "run_id"}
        client = self._get_client()
        client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl="public, max-age=31536000, immutable",
            Metadata=meta,
        )

    def presign(self, key: str, expires_seconds: int = 900) -> str:
        client = self._get_client()
        return client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_seconds,
        )

    def describe(self) -> str:
        p = self.prefix if self.prefix.endswith("/") else self.prefix + "/"
        return f"s3://{self.bucket}/{p}"


def resolve_backend(
    *,
    backend: str | None = None,
    local_root: str | Path | None = None,
    s3_client=None,
) -> Storage:
    """Pick S3 or local from env.

    ``IMAGE_HARVEST_STORE_BACKEND`` = ``s3`` | ``local`` | ``auto`` (default).
    ``auto`` → S3 when ``IMAGE_HARVEST_S3_BUCKET`` is set, else local.
    Explicit ``s3`` with no bucket raises ValueError (surfaced as error: by the tool).
    """
    choice = (backend or os.environ.get("IMAGE_HARVEST_STORE_BACKEND") or "auto").strip().lower()
    bucket = os.environ.get("IMAGE_HARVEST_S3_BUCKET") or ""
    if choice == "local" or (choice == "auto" and not bucket):
        return LocalStorage(local_root)
    if choice in ("s3", "auto"):
        return S3Storage(bucket or None, client=s3_client)
    raise ValueError(f"unknown IMAGE_HARVEST_STORE_BACKEND {choice!r}")


def store_bytes(
    data: bytes,
    storage: Storage,
    *,
    identity: ImageIdentity | None = None,
    origin_url: str = "",
) -> tuple[ImageIdentity, str, bool]:
    """Identify + content-addressed put. Returns (identity, key, uploaded).

    ``uploaded`` is False when ``head``/exists short-circuited — callers must
    still upsert an occurrence row; they must NOT skip metadata on a hit.
    """
    ident = identity or identify(data)
    key = s3_key_for(ident.sha256, ident.ext)
    if storage.exists(key):
        return ident, key, False
    meta = {
        "sha256": ident.sha256,
        "w": str(ident.width or ""),
        "h": str(ident.height or ""),
    }
    if origin_url:
        # Truncate — S3 user metadata values have a small size budget.
        meta["origin-url"] = origin_url[:1024]
    storage.put(key, data, content_type=ident.mime, metadata=meta)
    return ident, key, True
