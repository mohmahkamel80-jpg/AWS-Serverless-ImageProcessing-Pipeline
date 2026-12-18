#!/usr/bin/env bash
# End-to-end demo against a deployed stack:
#   1. ask the API for a pre-signed upload URL
#   2. upload the image straight to S3
#   3. poll until the Step Functions workflow finished
#   4. print the CloudFront URLs of the processed images
#
# Usage: scripts/demo.sh path/to/photo.jpg   (STACK_NAME defaults to serverless-image-pipeline)
set -euo pipefail

IMAGE="${1:?Usage: $0 path/to/image.(jpg|png|webp)}"
STACK_NAME="${STACK_NAME:-serverless-image-pipeline}"

command -v aws >/dev/null || { echo "aws CLI is required"; exit 1; }
command -v jq  >/dev/null || { echo "jq is required"; exit 1; }
[ -f "$IMAGE" ] || { echo "File not found: $IMAGE"; exit 1; }

case "${IMAGE,,}" in
  *.jpg|*.jpeg) CONTENT_TYPE="image/jpeg" ;;
  *.png)        CONTENT_TYPE="image/png" ;;
  *.webp)       CONTENT_TYPE="image/webp" ;;
  *) echo "Only .jpg, .png and .webp files are supported"; exit 1 ;;
esac

API_URL=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='ApiUrl'].OutputValue" --output text)
echo "API: $API_URL"

echo "1/4 Requesting pre-signed upload URL..."
RESPONSE=$(curl -sS -X POST "$API_URL/uploads" \
  -H 'Content-Type: application/json' \
  -d "$(jq -n --arg f "$(basename "$IMAGE")" --arg c "$CONTENT_TYPE" '{filename:$f, contentType:$c}')")
IMAGE_ID=$(echo "$RESPONSE" | jq -r '.imageId')
UPLOAD_URL=$(echo "$RESPONSE" | jq -r '.uploadUrl')
echo "    imageId: $IMAGE_ID"

echo "2/4 Uploading to S3..."
curl -sS --fail -X PUT -H "Content-Type: $CONTENT_TYPE" --data-binary "@$IMAGE" "$UPLOAD_URL"

echo "3/4 Waiting for processing..."
for attempt in $(seq 1 30); do
  STATUS_JSON=$(curl -sS "$API_URL/images/$IMAGE_ID")
  STATUS=$(echo "$STATUS_JSON" | jq -r '.status')
  echo "    [$attempt] status: $STATUS"
  case "$STATUS" in
    COMPLETED)
      echo "4/4 Done."
      echo "$STATUS_JSON" | jq .
      exit 0 ;;
    FAILED)
      echo "Processing failed:"
      echo "$STATUS_JSON" | jq .
      exit 1 ;;
  esac
  sleep 2
done

echo "Timed out waiting for the workflow. Check the Step Functions console and the DLQ."
exit 1
