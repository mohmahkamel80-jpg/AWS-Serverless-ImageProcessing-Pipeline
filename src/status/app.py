"""GET /images/{imageId} - return processing status and CloudFront URLs."""
import json
import logging
import os
import re
from decimal import Decimal

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

table = boto3.resource("dynamodb").Table(os.environ.get("TABLE_NAME", "images"))
CDN_DOMAIN = os.environ.get("CDN_DOMAIN", "")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Attributes that are safe and useful to return to API clients
PUBLIC_FIELDS = (
    "imageId",
    "status",
    "originalFilename",
    "contentType",
    "createdAt",
    "updatedAt",
    "processedAt",
    "width",
    "height",
    "format",
    "megapixels",
    "camera",
    "takenAt",
    "errorType",
)


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Cannot serialise {type(value)}")


def _response(status, payload):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload, default=_json_default),
    }


def _cdn_url(key):
    """Keys look like processed/<imageId>/thumbnail.webp; CloudFront's origin path already is /processed."""
    relative = key.split("/", 1)[1] if key.startswith("processed/") else key
    return f"https://{CDN_DOMAIN}/{relative}"


def handler(event, context):
    image_id = ((event.get("pathParameters") or {}).get("imageId") or "").lower()
    if not UUID_RE.match(image_id):
        return _response(400, {"message": "imageId must be a UUID."})

    item = table.get_item(Key={"imageId": image_id}).get("Item")
    if not item:
        return _response(404, {"message": "Image not found."})

    body = {field: item[field] for field in PUBLIC_FIELDS if field in item}
    if item.get("status") == "COMPLETED":
        body["urls"] = {
            "thumbnail": _cdn_url(item["thumbnailKey"]),
            "fullResolution": _cdn_url(item["fullKey"]),
        }
    return _response(200, body)
