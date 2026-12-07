"""Content-addressed object storage. Filesystem in tests; S3/MinIO when configured."""

from __future__ import annotations

import hashlib
from pathlib import Path

from regintel.config import Settings


class ObjectStore:
    def __init__(self, url: str) -> None:
        self.url = url
        if url.startswith("file://"):
            self.root = Path(url[len("file://") :])
            self.root.mkdir(parents=True, exist_ok=True)
            self.kind = "file"
        elif url.startswith("s3://"):
            self.root = None
            self.kind = "s3"
        else:
            raise ValueError(f"unsupported object store {url}")

    def put(self, data: bytes, media_type: str) -> tuple[str, str]:
        digest = hashlib.sha256(data).hexdigest()
        if self.kind == "file":
            assert self.root is not None
            dest = self.root / digest[:2] / digest[2:4] / digest
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                dest.write_bytes(data)
            return digest, f"file://{dest}"
        return self._put_s3(digest, data, media_type)

    def _put_s3(self, digest: str, data: bytes, media_type: str) -> tuple[str, str]:
        try:
            import boto3
            from botocore.client import Config
        except ImportError as exc:
            raise RuntimeError("boto3 is required for s3 object storage") from exc
        # s3://key:secret@host:port/bucket
        raw = self.url[len("s3://") :]
        creds, _, rest = raw.partition("@")
        access, _, secret = creds.partition(":")
        host, _, bucket = rest.partition("/")
        endpoint = host if host.startswith("http") else f"http://{host}"
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access,
            aws_secret_access_key=secret,
            config=Config(signature_version="s3v4"),
            region_name="us-east-1",
        )
        try:
            client.head_bucket(Bucket=bucket)
        except Exception:
            client.create_bucket(Bucket=bucket)
        key = f"raw/{digest[:2]}/{digest}"
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=media_type)
        return digest, f"s3://{bucket}/{key}"


def store_for(settings: Settings) -> ObjectStore:
    return ObjectStore(settings.object_store_url)


def read_storage_uri(uri: str) -> bytes | None:
    """Read a file:// object. memory:// and missing paths have no bytes to reuse."""
    if not uri or not uri.startswith("file://"):
        return None
    path = Path(uri[len("file://") :])
    if path.is_file():
        return path.read_bytes()
    return None
