# utils/s3_utils.py
import boto3
import uuid
from functools import lru_cache
from io import BytesIO

from botocore.config import Config
from django.conf import settings
from rest_framework import serializers

# How long a presigned download link stays valid. 24h so a CRM/website page
# left open all day still has working links; leaked links still die within a day.
PRESIGNED_URL_EXPIRY_SECONDS = 24 * 60 * 60


def _bucket_url_prefix():
    return (
        f"https://{settings.AWS_STORAGE_BUCKET_NAME}"
        f".s3.{settings.AWS_S3_REGION_NAME}.amazonaws.com/"
    )


@lru_cache(maxsize=1)
def _signing_client():
    # Presigning is a local computation (no network call), but building a
    # boto3 client is not cheap — reuse one across serializer rows.
    return boto3.client(
        "s3",
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=settings.AWS_S3_REGION_NAME,
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def presigned_url(stored_url, expires_in=PRESIGNED_URL_EXPIRY_SECONDS):
    """
    Turn a stored file URL into a short-lived presigned GET URL.

    `file_url` columns hold plain bucket URLs as built by upload_to_s3():
    https://{bucket}.s3.{region}.amazonaws.com/{key}. The text after the
    prefix is the raw S3 key (stored unencoded — keys may contain spaces or
    a literal "%"), so it is passed to boto3 as-is; boto3 does the encoding.
    URLs pointing anywhere else are returned unchanged.
    """
    if not stored_url:
        return stored_url
    prefix = _bucket_url_prefix()
    if not stored_url.startswith(prefix):
        return stored_url
    return _signing_client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": settings.AWS_STORAGE_BUCKET_NAME,
            "Key": stored_url[len(prefix):],
        },
        ExpiresIn=expires_in,
    )


class PresignedFileURLField(serializers.ReadOnlyField):
    """Read-only serializer field that exposes a stored file URL as a presigned one."""

    def to_representation(self, value):
        return presigned_url(value)


def upload_to_s3(file_obj, prefix="uploads/"):
    """
    Uploads a file-like object or raw bytes to AWS S3
    and returns its bucket URL (not publicly readable once the bucket is
    locked down — serve it through presigned_url()).

    Supports:
    - Django UploadedFile
    - BytesIO
    - raw bytes
    """

    if not file_obj:
        raise ValueError("No file object provided for upload.")

    s3 = boto3.client(
        "s3",
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=settings.AWS_S3_REGION_NAME,
    )

    # -------------------------
    # Normalize input
    # -------------------------
    content_type = "application/octet-stream"
    name = "file"

    # Case 1: raw bytes
    if isinstance(file_obj, (bytes, bytearray)):
        file_obj = BytesIO(file_obj)

    # Case 2: Django UploadedFile
    if hasattr(file_obj, "content_type"):
        content_type = file_obj.content_type or content_type

    if hasattr(file_obj, "name"):
        name = file_obj.name

    # Ensure file pointer is at start
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)

    if not hasattr(file_obj, "read"):
        raise ValueError("File object must implement read()")

    filename = f"{prefix}{uuid.uuid4()}_{name}"

    # -------------------------
    # Upload
    # -------------------------
    s3.upload_fileobj(
        file_obj,
        settings.AWS_STORAGE_BUCKET_NAME,
        filename,
        ExtraArgs={"ContentType": content_type},
    )

    # Stored as a plain bucket URL; API responses convert it to a presigned
    # URL via presigned_url() / PresignedFileURLField at read time.
    return f"{_bucket_url_prefix()}{filename}"
