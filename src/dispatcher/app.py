"""SQS consumer: turn S3 upload events into Step Functions executions.

Why a dispatcher in front of Step Functions?
  * SQS buffers bursts of uploads and Lambda scales its pollers gradually (MaximumConcurrency).
  * Failed batches are retried by SQS (visibility timeout) and finally parked in the DLQ.
  * Partial batch responses mean one bad record never forces the whole batch to be reprocessed.
  * Execution names are deterministic, so SQS "at-least-once" duplicates never start duplicate workflows.
"""
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import unquote_plus

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

sfn = boto3.client("stepfunctions")
table = boto3.resource("dynamodb").Table(os.environ.get("TABLE_NAME", "images"))
STATE_MACHINE_ARN = os.environ.get("STATE_MACHINE_ARN", "")

# uploads/<imageId>/<filename>
KEY_PATTERN = re.compile(r"^uploads/(?P<image_id>[0-9a-fA-F-]{36})/(?P<filename>[^/]+)$")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _execution_name(image_id, s3_object):
    """Deterministic and unique per object write (S3 'sequencer' increases for every PUT of the same key)."""
    suffix = s3_object.get("sequencer") or str(s3_object.get("eTag", ""))[:16]
    return re.sub(r"[^0-9A-Za-z_-]", "", f"{image_id}-{suffix}")[:80]


def process_s3_record(record):
    """Start a workflow for one S3 event record. Returns 'started', 'duplicate' or 'ignored'."""
    s3_info = record["s3"]
    bucket = s3_info["bucket"]["name"]
    s3_object = s3_info["object"]
    key = unquote_plus(s3_object["key"])  # S3 URL-encodes keys in event notifications

    match = KEY_PATTERN.match(key)
    if not match:
        logger.warning("Ignoring object outside the uploads/<id>/<file> layout: %s", key)
        return "ignored"
    image_id = match.group("image_id").lower()

    now = _now()
    table.update_item(
        Key={"imageId": image_id},
        UpdateExpression=(
            "SET #st = :st, #ua = :now, #sk = :sk, #sz = :sz, #ca = if_not_exists(#ca, :now) "
            "REMOVE #ttl"  # upload happened, keep the record
        ),
        ExpressionAttributeNames={
            "#st": "status",
            "#ua": "updatedAt",
            "#sk": "sourceKey",
            "#sz": "sizeBytes",
            "#ca": "createdAt",
            "#ttl": "expiresAt",
        },
        ExpressionAttributeValues={
            ":st": "PROCESSING",
            ":now": now,
            ":sk": key,
            ":sz": int(s3_object.get("size", 0)),
        },
    )

    try:
        sfn.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            name=_execution_name(image_id, s3_object),
            input=json.dumps(
                {
                    "imageId": image_id,
                    "bucket": bucket,
                    "key": key,
                    "sizeBytes": int(s3_object.get("size", 0)),
                }
            ),
        )
    except sfn.exceptions.ExecutionAlreadyExists:
        logger.info("Duplicate delivery, workflow already started for %s", image_id)
        return "duplicate"

    logger.info("Started workflow for image %s", image_id)
    return "started"


def handler(event, context):
    """SQS batch handler using partial batch responses (ReportBatchItemFailures)."""
    failures = []
    for sqs_record in event.get("Records", []):
        try:
            body = json.loads(sqs_record["body"])
            if body.get("Event") == "s3:TestEvent":  # sent once when the notification is configured
                continue
            for s3_record in body.get("Records", []):
                process_s3_record(s3_record)
        except Exception:  # noqa: BLE001 - any failure must send the message back to the queue
            logger.exception("Failed to process SQS message %s", sqs_record.get("messageId"))
            failures.append({"itemIdentifier": sqs_record["messageId"]})
    return {"batchItemFailures": failures}
