"""Lambda handlers invoked by the Step Functions workflow.

One code package, four functions (all share the Pillow layer):
  validate          -> reject bad uploads early (raises ValidationError)
  resize            -> thumbnail (final) or full-resolution (intermediate, lossless PNG)
  watermark         -> stamp the full-resolution image and write the final file
  extract_metadata  -> dimensions / EXIF written to DynamoDB
"""
import logging
import os
from decimal import Decimal

import boto3

import imageops

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

s3 = boto3.client("s3")

CACHE_CONTROL = "public, max-age=31536000, immutable"  # processed files never change: cache for a year


def _read_object(bucket, key):
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def _quality():
    return int(os.environ.get("QUALITY", "85"))


def _output_format():
    return os.environ.get("OUTPUT_FORMAT", "WEBP")


def validate(event, context):
    bucket, key = event["bucket"], event["key"]
    max_bytes = int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024

    size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
    if size == 0:
        raise imageops.ValidationError("Uploaded file is empty")
    if size > max_bytes:
        raise imageops.ValidationError(f"File is {size} bytes, above the limit of {max_bytes} bytes")

    result = imageops.inspect(_read_object(bucket, key), max_pixels=int(os.environ.get("MAX_PIXELS", "50000000")))
    result["sizeBytes"] = size
    logger.info("Validated %s: %s", key, result)
    return result


def resize(event, context):
    variant = event["variant"]
    sizes = {
        "thumbnail": int(os.environ.get("THUMBNAIL_MAX_PX", "320")),
        "full": int(os.environ.get("FULL_MAX_PX", "1920")),
    }
    if variant not in sizes:
        raise ValueError(f"Unknown variant {variant!r}")

    image = imageops.load(_read_object(event["bucket"], event["key"]))
    resized = imageops.resize_to_fit(image, sizes[variant])

    if variant == "thumbnail":
        body, content_type, ext = imageops.encode(resized, _output_format(), _quality())
        key = f"processed/{event['imageId']}/thumbnail.{ext}"
        extra = {"CacheControl": CACHE_CONTROL}
    else:
        # Intermediate file for the watermark step. Lossless, so the image is only lossy-compressed once.
        body, content_type, ext = imageops.encode(resized, "PNG")
        key = f"intermediate/{event['imageId']}/full.{ext}"
        extra = {}

    s3.put_object(Bucket=os.environ["DEST_BUCKET"], Key=key, Body=body, ContentType=content_type, **extra)
    logger.info("Wrote %s (%dx%d, %d bytes)", key, resized.width, resized.height, len(body))
    return {"key": key, "width": resized.width, "height": resized.height, "sizeBytes": len(body)}


def watermark(event, context):
    bucket = os.environ["DEST_BUCKET"]
    image = imageops.load(_read_object(bucket, event["key"]))
    marked = imageops.apply_watermark(image, os.environ.get("WATERMARK_TEXT", "Serverless Image Pipeline"))

    body, content_type, ext = imageops.encode(marked, _output_format(), _quality())
    key = f"processed/{event['imageId']}/full.{ext}"
    s3.put_object(
        Bucket=bucket, Key=key, Body=body, ContentType=content_type, CacheControl=CACHE_CONTROL
    )
    logger.info("Wrote %s (%dx%d, %d bytes)", key, marked.width, marked.height, len(body))
    return {"key": key, "width": marked.width, "height": marked.height, "sizeBytes": len(body)}


def extract_metadata(event, context):
    info = imageops.extract_metadata(_read_object(event["bucket"], event["key"]))

    # DynamoDB (boto3 resource) needs Decimal instead of float
    values = {name: Decimal(str(value)) if isinstance(value, float) else value for name, value in info.items()}
    names = {f"#a{i}": name for i, name in enumerate(values)}
    expression = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(values)))
    expression_values = {f":v{i}": value for i, value in enumerate(values.values())}

    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    table.update_item(
        Key={"imageId": event["imageId"]},
        UpdateExpression=expression,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=expression_values,
    )
    logger.info("Stored metadata for %s: %s", event["imageId"], info)
    return {"width": info["width"], "height": info["height"], "format": info["format"]}
