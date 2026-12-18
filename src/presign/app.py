"""POST /uploads - create an image record and return a pre-signed S3 upload URL.

Request body (JSON):  {"filename": "cat.jpg", "contentType": "image/jpeg"}
Response (JSON):      {"imageId", "uploadUrl", "method", "headers", "expiresInSeconds", "statusUrl"}

The browser/client then PUTs the file straight to S3 with the returned URL, so the
image bytes never pass through API Gateway or Lambda.
"""
import base64
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

import boto3
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# SigV4 + virtual-hosted addressing so pre-signed URLs work in every region
s3 = boto3.client("s3", config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
table = boto3.resource("dynamodb").Table(os.environ.get("TABLE_NAME", "images"))

SOURCE_BUCKET = os.environ.get("SOURCE_BUCKET", "")
URL_TTL_SECONDS = 300
PENDING_TTL_SECONDS = 24 * 3600  # DynamoDB TTL removes records whose upload never happened

ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}


def sanitize_filename(name):
    """Keep only a safe basename so the S3 key can't be manipulated."""
    name = os.path.basename(str(name or "")).strip()
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:100]
    return name or "upload"


def _response(status, payload):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def _parse_body(event):
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    return json.loads(raw)


def handler(event, context):
    try:
        body = _parse_body(event)
    except (ValueError, UnicodeDecodeError):
        return _response(400, {"message": "Request body must be valid JSON."})
    if not isinstance(body, dict):
        return _response(400, {"message": "Request body must be a JSON object."})

    content_type = str(body.get("contentType", "")).lower()
    if content_type not in ALLOWED_CONTENT_TYPES:
        return _response(
            400,
            {"message": "contentType must be one of: " + ", ".join(sorted(ALLOWED_CONTENT_TYPES))},
        )

    filename = sanitize_filename(body.get("filename"))
    image_id = str(uuid.uuid4())
    key = f"uploads/{image_id}/{filename}"
    now = datetime.now(timezone.utc)

    upload_url = s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": SOURCE_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=URL_TTL_SECONDS,
        HttpMethod="PUT",
    )

    table.put_item(
        Item={
            "imageId": image_id,
            "status": "PENDING_UPLOAD",
            "originalFilename": filename,
            "contentType": content_type,
            "sourceKey": key,
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
            "expiresAt": int(time.time()) + PENDING_TTL_SECONDS,
        }
    )
    logger.info("Issued upload URL", extra={"imageId": image_id, "key": key})

    return _response(
        200,
        {
            "imageId": image_id,
            "uploadUrl": upload_url,
            "method": "PUT",
            "headers": {"Content-Type": content_type},
            "expiresInSeconds": URL_TTL_SECONDS,
            "statusUrl": f"/images/{image_id}",
        },
    )
