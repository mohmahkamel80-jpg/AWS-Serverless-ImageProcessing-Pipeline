"""Unit tests for the Lambda handlers with boto3 replaced by mocks (no AWS account or network needed)."""
import importlib.util
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
IMAGE_ID = "123e4567-e89b-42d3-a456-426614174000"


def load_module(name, relative_path):
    """Import a handler module under a unique name (several of them are called app.py)."""
    fake_modules = {
        "boto3": mock.MagicMock(),
        "botocore": mock.MagicMock(),
        "botocore.config": mock.MagicMock(),
    }
    env = {
        "TABLE_NAME": "images",
        "SOURCE_BUCKET": "source-bucket",
        "STATE_MACHINE_ARN": "arn:aws:states:eu-west-1:111111111111:stateMachine:wf",
        "CDN_DOMAIN": "d111111abcdef8.cloudfront.net",
    }
    with mock.patch.dict(sys.modules, fake_modules), mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relative_path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


presign = load_module("presign_app", "src/presign/app.py")
status = load_module("status_app", "src/status/app.py")
dispatcher = load_module("dispatcher_app", "src/dispatcher/app.py")


def s3_record(key=f"uploads/{IMAGE_ID}/cat.jpg", size=1234, sequencer="0055AED6DCD90281E5"):
    return {"s3": {"bucket": {"name": "source-bucket"}, "object": {"key": key, "size": size, "sequencer": sequencer}}}


def sqs_event(*bodies):
    return {"Records": [{"messageId": f"m{i}", "body": json.dumps(body)} for i, body in enumerate(bodies)]}


class PresignTests(unittest.TestCase):
    def setUp(self):
        presign.s3 = mock.MagicMock()
        presign.s3.generate_presigned_url.return_value = "https://example.com/signed"
        presign.table = mock.MagicMock()
        presign.SOURCE_BUCKET = "source-bucket"

    def call(self, body):
        return presign.handler({"body": json.dumps(body)}, None)

    def test_returns_upload_url_and_stores_pending_record(self):
        response = self.call({"filename": "cat.jpg", "contentType": "image/jpeg"})
        self.assertEqual(response["statusCode"], 200)
        payload = json.loads(response["body"])
        self.assertEqual(payload["uploadUrl"], "https://example.com/signed")
        self.assertEqual(payload["headers"], {"Content-Type": "image/jpeg"})

        params = presign.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(params["Bucket"], "source-bucket")
        self.assertEqual(params["Key"], f"uploads/{payload['imageId']}/cat.jpg")
        item = presign.table.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["status"], "PENDING_UPLOAD")
        self.assertIn("expiresAt", item)

    def test_rejects_unsupported_content_type(self):
        self.assertEqual(self.call({"filename": "x.gif", "contentType": "image/gif"})["statusCode"], 400)
        presign.table.put_item.assert_not_called()

    def test_rejects_invalid_json(self):
        self.assertEqual(presign.handler({"body": "{not json"}, None)["statusCode"], 400)

    def test_filename_cannot_escape_the_key_prefix(self):
        self.assertEqual(presign.sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(presign.sanitize_filename("my cat (1).jpg"), "my_cat__1_.jpg")
        self.assertEqual(presign.sanitize_filename(""), "upload")
        self.assertEqual(presign.sanitize_filename(None), "upload")


class StatusTests(unittest.TestCase):
    def setUp(self):
        status.table = mock.MagicMock()
        status.CDN_DOMAIN = "d111111abcdef8.cloudfront.net"

    def call(self, image_id):
        return status.handler({"pathParameters": {"imageId": image_id}}, None)

    def test_invalid_id(self):
        self.assertEqual(self.call("not-a-uuid")["statusCode"], 400)

    def test_not_found(self):
        status.table.get_item.return_value = {}
        self.assertEqual(self.call(IMAGE_ID)["statusCode"], 404)

    def test_completed_returns_cloudfront_urls(self):
        status.table.get_item.return_value = {
            "Item": {
                "imageId": IMAGE_ID,
                "status": "COMPLETED",
                "width": Decimal("4000"),
                "megapixels": Decimal("12.5"),
                "thumbnailKey": f"processed/{IMAGE_ID}/thumbnail.webp",
                "fullKey": f"processed/{IMAGE_ID}/full.webp",
                "sourceKey": "should-not-leak",
            }
        }
        response = self.call(IMAGE_ID)
        body = json.loads(response["body"])
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(body["urls"]["thumbnail"], f"https://d111111abcdef8.cloudfront.net/{IMAGE_ID}/thumbnail.webp")
        self.assertEqual(body["width"], 4000)
        self.assertEqual(body["megapixels"], 12.5)
        self.assertNotIn("sourceKey", body)

    def test_processing_has_no_urls(self):
        status.table.get_item.return_value = {"Item": {"imageId": IMAGE_ID, "status": "PROCESSING"}}
        self.assertNotIn("urls", json.loads(self.call(IMAGE_ID)["body"]))


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        dispatcher.sfn = mock.MagicMock()
        dispatcher.sfn.exceptions.ExecutionAlreadyExists = type("ExecutionAlreadyExists", (Exception,), {})
        dispatcher.table = mock.MagicMock()

    def test_starts_one_execution_per_upload(self):
        result = dispatcher.handler(sqs_event({"Records": [s3_record()]}), None)
        self.assertEqual(result, {"batchItemFailures": []})
        call = dispatcher.sfn.start_execution.call_args.kwargs
        self.assertEqual(json.loads(call["input"]), {
            "imageId": IMAGE_ID, "bucket": "source-bucket", "key": f"uploads/{IMAGE_ID}/cat.jpg", "sizeBytes": 1234,
        })
        self.assertEqual(call["name"], f"{IMAGE_ID}-0055AED6DCD90281E5")
        update = dispatcher.table.update_item.call_args.kwargs
        self.assertEqual(update["ExpressionAttributeValues"][":st"], "PROCESSING")
        self.assertIn("REMOVE #ttl", update["UpdateExpression"])

    def test_url_encoded_keys_are_decoded(self):
        key = f"uploads/{IMAGE_ID}/my+cat%281%29.jpg"
        dispatcher.handler(sqs_event({"Records": [s3_record(key=key)]}), None)
        self.assertEqual(json.loads(dispatcher.sfn.start_execution.call_args.kwargs["input"])["key"],
                         f"uploads/{IMAGE_ID}/my cat(1).jpg")

    def test_duplicate_delivery_is_not_an_error(self):
        dispatcher.sfn.start_execution.side_effect = dispatcher.sfn.exceptions.ExecutionAlreadyExists()
        self.assertEqual(dispatcher.handler(sqs_event({"Records": [s3_record()]}), None), {"batchItemFailures": []})

    def test_s3_test_event_is_skipped(self):
        dispatcher.handler(sqs_event({"Event": "s3:TestEvent"}), None)
        dispatcher.sfn.start_execution.assert_not_called()

    def test_unexpected_key_layout_is_ignored_not_retried(self):
        result = dispatcher.handler(sqs_event({"Records": [s3_record(key="somewhere/else.jpg")]}), None)
        self.assertEqual(result, {"batchItemFailures": []})
        dispatcher.sfn.start_execution.assert_not_called()

    def test_only_the_failing_message_is_reported(self):
        good = {"Records": [s3_record()]}
        event = sqs_event(good, good)
        event["Records"][1]["body"] = "{broken json"  # poison message -> retried, then DLQ
        result = dispatcher.handler(event, None)
        self.assertEqual(result, {"batchItemFailures": [{"itemIdentifier": "m1"}]})

    def test_service_error_returns_message_to_queue(self):
        dispatcher.sfn.start_execution.side_effect = RuntimeError("ThrottlingException")
        result = dispatcher.handler(sqs_event({"Records": [s3_record()]}), None)
        self.assertEqual(result, {"batchItemFailures": [{"itemIdentifier": "m0"}]})


if __name__ == "__main__":
    unittest.main()
