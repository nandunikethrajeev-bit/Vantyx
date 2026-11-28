"""VANTYX Persistent Storage Service.

Provides seamless, zero-cost persistent artifact storage for rendered MP4 shorts
and thumbnails across ephemeral compute runners (e.g. GitHub Actions) and sleeping
backend instances (e.g. Render Free web service).

Supported Providers:
1. Cloudflare R2 (S3-compatible, 10 GB free tier, zero egress fees)
2. S3-compatible cloud storage (Supabase S3, MinIO, Backblaze B2)
3. Local disk fallback (development, tests, operator staging)

Uses Python's standard library (urllib.request + hashlib/hmac for AWS Signature Version 4)
or boto3 if installed, ensuring zero required extra pip dependencies.
"""

import hashlib
import hmac
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple
import urllib.parse
import urllib.request
import urllib.error

from app.core.config import settings
from app.core.logging import logger
from app.db.models.production import RenderJob


class AwsSigV4Client:
    """Lightweight pure standard library AWS SigV4 client for S3/R2 compatible storage."""

    def __init__(
        self,
        endpoint_url: str,
        bucket_name: str,
        access_key: str,
        secret_key: str,
        region: str = "auto",
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket_name = bucket_name
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region

    def _sign(self, key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    def _get_signature_key(self, date_stamp: str) -> bytes:
        k_date = self._sign(("AWS4" + self.secret_key).encode("utf-8"), date_stamp)
        k_region = self._sign(k_date, self.region)
        k_service = self._sign(k_region, "s3")
        k_signing = self._sign(k_service, "aws4_request")
        return k_signing

    def upload_file(self, local_path: str, key: str, content_type: str = "application/octet-stream") -> str:
        """Upload file using standard library PUT with AWS SigV4 authorization."""
        with open(local_path, "rb") as f:
            data = f.read()

        payload_hash = hashlib.sha256(data).hexdigest()
        t = datetime.now(timezone.utc)
        amz_date = t.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = t.strftime("%Y%m%d")

        # Key without leading slash
        clean_key = key.lstrip("/")
        # URL construction
        parsed_endpoint = urllib.parse.urlparse(self.endpoint_url)
        host = parsed_endpoint.netloc
        canonical_uri = f"/{self.bucket_name}/{urllib.parse.quote(clean_key, safe='-_.~/')}"
        full_url = f"{self.endpoint_url}{canonical_uri}"

        canonical_headers = (
            f"content-type:{content_type}\n"
            f"host:{host}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "content-type;host;x-amz-content-sha256;x-amz-date"
        canonical_request = (
            f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )

        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = (
            f"{algorithm}\n{amz_date}\n{credential_scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        signing_key = self._get_signature_key(date_stamp)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        authorization_header = (
            f"{algorithm} Credential={self.access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        headers = {
            "Content-Type": content_type,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": authorization_header,
        }

        req = urllib.request.Request(full_url, data=data, headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"S3 upload returned unexpected status: {resp.status}")

        return full_url

    def download_file(self, key: str, dest_path: str) -> None:
        """Download file from S3 using SigV4 GET request."""
        clean_key = key.lstrip("/")
        parsed_endpoint = urllib.parse.urlparse(self.endpoint_url)
        host = parsed_endpoint.netloc
        canonical_uri = f"/{self.bucket_name}/{urllib.parse.quote(clean_key, safe='-_.~/')}"
        full_url = f"{self.endpoint_url}{canonical_uri}"

        t = datetime.now(timezone.utc)
        amz_date = t.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = t.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(b"").hexdigest()

        canonical_headers = (
            f"host:{host}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = (
            f"GET\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )

        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = (
            f"{algorithm}\n{amz_date}\n{credential_scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        signing_key = self._get_signature_key(date_stamp)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        authorization_header = (
            f"{algorithm} Credential={self.access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        headers = {
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": authorization_header,
        }

        req = urllib.request.Request(full_url, headers=headers, method="GET")
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest_path, "wb") as out_file:
            shutil.copyfileobj(resp, out_file)


class PersistentStorageService:
    """Unified persistent artifact storage service supporting Cloudflare R2 and local disk."""

    @classmethod
    def is_cloud_storage_configured(cls) -> bool:
        """Check if R2 or S3 credentials are configured."""
        if settings.STORAGE_PROVIDER in ("r2", "s3"):
            return bool(settings.R2_ACCESS_KEY_ID and settings.R2_SECRET_ACCESS_KEY)
        # Auto-detect if credentials provided even if provider is default
        return bool(
            (settings.R2_ACCOUNT_ID or settings.R2_ENDPOINT_URL)
            and settings.R2_ACCESS_KEY_ID
            and settings.R2_SECRET_ACCESS_KEY
        )

    @classmethod
    def _get_client(cls) -> Optional[AwsSigV4Client]:
        if not cls.is_cloud_storage_configured():
            return None

        endpoint = settings.R2_ENDPOINT_URL
        if not endpoint and settings.R2_ACCOUNT_ID:
            endpoint = f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
        if not endpoint:
            return None

        return AwsSigV4Client(
            endpoint_url=endpoint,
            bucket_name=settings.R2_BUCKET_NAME,
            access_key=settings.R2_ACCESS_KEY_ID,
            secret_key=settings.R2_SECRET_ACCESS_KEY,
            region="auto",
        )

    @classmethod
    async def upload_render_artifacts(
        cls,
        render_job: RenderJob,
        mp4_path: str,
        thumb_path: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Upload completed MP4 short and thumbnail to persistent storage.

        Returns: (storage_key, storage_url, thumbnail_storage_key)
        """
        if not os.path.exists(mp4_path):
            raise FileNotFoundError(f"Cannot upload missing MP4 file: {mp4_path}")

        mp4_filename = os.path.basename(mp4_path)
        date_folder = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        video_key = f"renders/{date_folder}/{mp4_filename}"

        client = cls._get_client()
        if not client:
            logger.info(
                f"[PersistentStorage] Cloud storage not configured. Retaining local artifact: {mp4_path}"
            )
            return None, None, None

        logger.info(f"[PersistentStorage] Uploading render #{render_job.id} to R2: {video_key}")
        try:
            url = client.upload_file(mp4_path, video_key, content_type="video/mp4")
            public_url = url
            if settings.R2_PUBLIC_URL:
                public_url = f"{settings.R2_PUBLIC_URL.rstrip('/')}/{video_key}"

            thumb_key = None
            if thumb_path and os.path.exists(thumb_path):
                thumb_filename = os.path.basename(thumb_path)
                thumb_key = f"thumbnails/{date_folder}/{thumb_filename}"
                client.upload_file(thumb_path, thumb_key, content_type="image/jpeg")

            logger.info(f"[PersistentStorage] Successfully stored #{render_job.id} at {public_url}")
            return video_key, public_url, thumb_key

        except Exception as exc:
            logger.error(f"[PersistentStorage] Upload failed for render #{render_job.id}: {exc}")
            return None, None, None

    @classmethod
    async def ensure_local_media_available(cls, render_job: RenderJob) -> Optional[str]:
        """Ensure that the rendered MP4 file is available on local disk.

        If the file exists locally, returns the local path immediately.
        If running on a fresh container/runner where the local file is absent,
        downloads it from persistent R2/S3 storage into the local export cache.
        """
        if render_job.output_file_path and os.path.exists(render_job.output_file_path):
            if os.path.getsize(render_job.output_file_path) > 1024:
                return render_job.output_file_path

        # If not on local disk, check if persistent storage key is present
        storage_key = getattr(render_job, "storage_key", None)
        if not storage_key:
            logger.warning(
                f"[PersistentStorage] Job #{render_job.id} has no local file and no storage_key registered."
            )
            return None

        client = cls._get_client()
        if not client:
            logger.error(
                f"[PersistentStorage] Cannot download key '{storage_key}': Cloud storage not configured."
            )
            return None

        export_dir = Path(settings.EXPORT_DIR).resolve()
        export_dir.mkdir(parents=True, exist_ok=True)
        dest_filename = os.path.basename(storage_key)
        dest_path = str(export_dir / dest_filename)

        logger.info(f"[PersistentStorage] Retrieving media from R2 ({storage_key}) -> {dest_path}")
        try:
            client.download_file(storage_key, dest_path)
            if os.path.exists(dest_path) and os.path.getsize(dest_path) > 1024:
                render_job.output_file_path = dest_path
                return dest_path
            else:
                logger.error(f"[PersistentStorage] Download completed but file empty: {dest_path}")
                return None
        except Exception as exc:
            logger.error(f"[PersistentStorage] Failed to download {storage_key}: {exc}")
            return None
