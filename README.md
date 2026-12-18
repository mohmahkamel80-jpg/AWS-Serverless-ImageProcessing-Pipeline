# Serverless Image Processing Pipeline

A serverless, event-driven pipeline on AWS. A client uploads an image straight to S3 using a pre-signed URL. The upload event goes through SQS to a Lambda dispatcher, which starts a Step Functions workflow. The workflow validates the image, creates a thumbnail, resizes and watermarks the full-resolution version, and extracts metadata. CloudFront serves the processed images worldwide, and SNS reports success or failure.

Everything is defined as code with AWS SAM (CloudFormation). One `sam deploy` creates the whole stack.

![Solution architecture](architecture/architecture.png)

*The editable source is [`architecture/architecture.drawio`](architecture/architecture.drawio). Open it at [app.diagrams.net](https://app.diagrams.net). A vector copy is in [`architecture.svg`](architecture/architecture.svg).*

## Table of contents

1. [How it works](#how-it-works)
2. [AWS services and why each one is used](#aws-services-and-why-each-one-is-used)
3. [Step Functions workflow](#step-functions-workflow)
4. [Design decisions](#design-decisions)
5. [Security](#security)
6. [Repository structure](#repository-structure)
7. [Deploy](#deploy)
8. [Try it](#try-it)
9. [API reference](#api-reference)
10. [Configuration](#configuration)
11. [Operations: monitoring, failures and redrive](#operations-monitoring-failures-and-redrive)
12. [Cost](#cost)
13. [Tests](#tests)
14. [Clean up](#clean-up)
15. [Learning outcomes](#learning-outcomes)
16. [Limitations and next steps](#limitations-and-next-steps)

## How it works

The numbers match the badges in the diagram.

| # | Step |
|---|------|
| 1 | The client calls `POST /uploads` on API Gateway with a file name and content type. |
| 2 | The **presign** Lambda creates a `PENDING_UPLOAD` record in DynamoDB and returns a pre-signed S3 `PUT` URL, valid for 5 minutes. |
| 3 | The client uploads the image **directly to S3** with that URL. The bytes never pass through API Gateway or Lambda. |
| 4 | S3 sends an `ObjectCreated` event for the `uploads/` prefix to an **SQS queue**. |
| 5 | The **dispatcher** Lambda polls the queue in batches of up to 10. It sets the record to `PROCESSING` and starts one Step Functions execution per image. |
| 6 | The **workflow** runs **validate**, then three branches in parallel: **thumbnail**, **resize + watermark**, and **metadata extraction**. |
| 7 | The results are written to the **processed** S3 bucket (`processed/<imageId>/thumbnail.webp` and `full.webp`). |
| 8 | The workflow marks the record `COMPLETED` in DynamoDB (direct service integration, no Lambda) and publishes to **SNS**. |
| 9 | **CloudFront** reads the private bucket through Origin Access Control and caches the files at the edge. |
| 10 | The client polls `GET /images/{imageId}` and receives the CloudFront URLs when the status is `COMPLETED`. |

If a message cannot be dispatched after 3 attempts, SQS moves it to the **dead-letter queue** and a CloudWatch alarm notifies the SNS topic. If the workflow fails, the image is marked `FAILED` and an SNS message is published.

## AWS services and why each one is used

| Service | Role in this project | Key configuration |
|---|---|---|
| **S3, source bucket** | Receives original uploads | Public access blocked, SSE-S3, TLS-only bucket policy, CORS for browser `PUT`, event notification on `uploads/` to SQS, lifecycle rule (Standard-IA after 30 days, expire after 365) |
| **S3, processed bucket** | Stores thumbnails and full-resolution results | Private, readable only by this CloudFront distribution (bucket policy with `AWS:SourceArn`), lifecycle rules (delete `intermediate/` after 1 day, Intelligent-Tiering for `processed/` after 30 days) |
| **SQS** | Buffers upload events and decouples S3 from processing | Visibility timeout 180 s (6x the consumer timeout), long polling, SSE, `maxReceiveCount = 3` |
| **SQS dead-letter queue** | Parks events that keep failing | 14-day retention, CloudWatch alarm on any visible message |
| **Lambda (7 functions)** | Presign, status, dispatcher, validate, resize, watermark, metadata | Python 3.12, least-privilege IAM role per function, X-Ray tracing |
| **Lambda layer** | Packages Pillow once for all image functions | Built by `sam build` from `layers/pillow/requirements.txt` |
| **Step Functions (Standard)** | Orchestrates validate, parallel processing, store, notify | Retries with backoff, `Catch` to a failure path, CloudWatch Logs, X-Ray |
| **API Gateway (HTTP API)** | Public endpoints for upload URLs and status | Throttling (10 req/s, burst 20), CORS |
| **DynamoDB** | Image metadata and status | On-demand billing, GSI on `status` + `createdAt`, TTL for abandoned uploads, point-in-time recovery |
| **CloudFront** | Low-latency global delivery | Origin Access Control, HTTPS redirect, compression, HTTP/2 and HTTP/3, managed caching and security-header policies |
| **SNS** | Completion, failure and alarm notifications | Optional email subscription via a template parameter |
| **CloudWatch** | Workflow logs and DLQ alarm | 14-day log retention |

## Step Functions workflow

The definition is in [`statemachine/image_workflow.asl.json`](statemachine/image_workflow.asl.json).

```mermaid
flowchart TD
    A([Start: imageId, bucket, key]) --> B[ValidateImage]
    B -->|ok| C{{ProcessImage - Parallel}}
    B -->|error| F[RecordFailure]
    C --> C1[CreateThumbnail]
    C --> C2[ResizeFullRes] --> C3[ApplyWatermark]
    C --> C4[ExtractMetadata]
    C1 --> D
    C3 --> D
    C4 --> D
    C -->|error| F
    D[StoreResult: DynamoDB COMPLETED] --> E[NotifySuccess: SNS] --> G([Succeed])
    F[RecordFailure: DynamoDB FAILED] --> H[NotifyFailure: SNS] --> I([Fail])
```

- **Validate** checks file size, format (JPEG, PNG or WebP), pixel count (decompression-bomb protection) and file integrity. A bad file raises `ValidationError` and goes straight to the failure path without wasting retries.
- **Retries:** transient Lambda errors (`ServiceException`, `TooManyRequestsException`, and so on) are retried 3 times with exponential backoff.
- **Parallel branches:** the thumbnail, the resize + watermark chain and the metadata extraction are independent, so they run at the same time.
- **Direct integrations:** the DynamoDB update and the SNS publish are made by Step Functions itself. This removes two Lambda functions that would only forward a call.

## Design decisions

**Why SQS between S3 and the workflow?** S3 could trigger Lambda directly, but the queue adds three things:
1. *Buffering.* A burst of thousands of uploads is absorbed by the queue. `MaximumConcurrency: 5` on the event source mapping limits how fast workflows start.
2. *Retries.* If the dispatcher fails or Step Functions throttles, the message becomes visible again after the visibility timeout. After 3 failed receives it moves to the DLQ, where nothing is lost and it can be redriven.
3. *Partial batch failure.* With `ReportBatchItemFailures`, one poison message does not cause the other 9 in the batch to be reprocessed.

**Why a dispatcher Lambda in front of Step Functions?** Standard workflows can run for up to a year and are priced per state transition. The queue-driven dispatcher gives one execution per image and keeps SQS's retry behaviour. The execution name is `<imageId>-<S3 sequencer>`, so SQS's at-least-once delivery cannot start duplicate workflows (`ExecutionAlreadyExists` is treated as success).

**Why a Standard workflow?** The pipeline needs durable, auditable execution history and per-step retries. Express workflows are cheaper for very high volumes of short jobs and would be a reasonable alternative at scale.

**Why a Lambda layer?** Pillow contains compiled code and is larger than the rest of the project combined. Putting it in a layer keeps the function packages tiny, makes deployments fast, and lets all four image functions share one copy. The project uses Python with Pillow. The same pattern works with Node.js and Sharp.

**Why upload with a pre-signed URL?** API Gateway limits payloads to 10 MB and Lambda to 6 MB. With a pre-signed URL the client uploads up to the configured limit (20 MB by default) straight to S3. This also avoids paying for compute while bytes are moving.

**Why is the full-size intermediate a PNG?** The resize step writes a lossless PNG to `intermediate/`. The watermark step then encodes the final WebP, so the image is compressed with a lossy codec only once. The intermediate objects are deleted after 1 day by a lifecycle rule.

**CloudFront cache behaviour.** Processed files are named by the image ID and never change, so they are stored with `Cache-Control: public, max-age=31536000, immutable`. The `CachingOptimized` managed policy honours that header, so edge locations keep the files for a year. If an image must be replaced, upload it again and a new image ID (and URL) is created, so cache invalidation is never needed. The origin path `/processed` means the bucket's `intermediate/` prefix is never reachable through the CDN.

**S3 lifecycle rules.**

| Bucket | Prefix | Rule |
|---|---|---|
| Source | `uploads/` | Transition to Standard-IA after 30 days, expire after 365 days |
| Source | whole bucket | Abort incomplete multipart uploads after 7 days |
| Processed | `intermediate/` | Expire after 1 day |
| Processed | `processed/` | Transition to Intelligent-Tiering after 30 days |
| Processed | whole bucket | Abort incomplete multipart uploads after 7 days |

## Security

- Both buckets block all public access and require TLS. Only CloudFront can read `processed/*`.
- Each Lambda function has its own IAM role limited to the exact actions and prefixes it needs (for example the validate function can only read `uploads/*`).
- The pre-signed URL is signed for one key and one content type, expires in 5 minutes, and the file name is sanitised so a client cannot write outside `uploads/<imageId>/`.
- The status endpoint validates the ID format and returns only a whitelist of fields (internal S3 keys are never exposed).
- Uploads are validated by decoding the file, not by trusting the extension or content type. A pixel limit protects against decompression bombs.
- GPS data in EXIF is never read or stored, and processed images carry no EXIF at all.
- The queue policy only allows `s3.amazonaws.com` from the source bucket in this account (`aws:SourceArn` and `aws:SourceAccount`).
- Queues and buckets are encrypted at rest.

## Repository structure

```
.
├── template.yaml                  # SAM/CloudFormation: all infrastructure
├── samconfig.toml                 # sam build / deploy defaults
├── statemachine/
│   └── image_workflow.asl.json    # Step Functions definition
├── layers/pillow/
│   └── requirements.txt           # Pillow Lambda layer
├── src/
│   ├── presign/app.py             # POST /uploads
│   ├── status/app.py              # GET /images/{imageId}
│   ├── dispatcher/app.py          # SQS consumer, starts workflows
│   └── processor/
│       ├── handlers.py            # validate / resize / watermark / metadata handlers
│       └── imageops.py            # image logic (pure Python, easy to test)
├── tests/                         # unit tests (no AWS account needed)
├── scripts/demo.sh                # end-to-end demo from the command line
├── demo-web/index.html            # minimal browser upload page
└── architecture/
    ├── architecture.drawio        # editable diagram
    ├── architecture.svg / .png    # exported diagram
    └── generate_diagram.py        # regenerates all three from one spec
```

## Deploy

### Prerequisites

- An AWS account and the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) configured (`aws configure`)
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Docker (used by `sam build --use-container` so Pillow is compiled for Lambda's Linux environment)
- `jq` and `curl` for the demo script

### Steps

```bash
git clone <your-repository-url>
cd serverless-image-pipeline

sam build
sam deploy --guided        # accept the defaults, optionally set NotificationEmail
```

CloudFront distributions take a few minutes to deploy, so the first deployment typically takes 5 to 10 minutes. When it finishes, the stack outputs include `ApiUrl` and `CloudFrontDomain`.

If you set `NotificationEmail`, confirm the subscription email that SNS sends you.

## Try it

### Command line

```bash
scripts/demo.sh path/to/photo.jpg
```

The script requests an upload URL, uploads the file, waits for the workflow and prints the CloudFront URLs:

```json
{
  "imageId": "8c1b0f0e-...",
  "status": "COMPLETED",
  "width": 4032,
  "height": 3024,
  "format": "JPEG",
  "urls": {
    "thumbnail": "https://dxxxxxxxx.cloudfront.net/8c1b0f0e-.../thumbnail.webp",
    "fullResolution": "https://dxxxxxxxx.cloudfront.net/8c1b0f0e-.../full.webp"
  }
}
```

### Browser

Open `demo-web/index.html` in a browser, paste the `ApiUrl`, choose an image and press **Upload and process**. This works with the default `AllowedOrigin` of `*`.

### Watch it run

- **Step Functions console:** open the state machine and select the latest execution to see the graph and each step's timing.
- **CloudWatch Logs:** each Lambda function has its own log group, and the workflow logs to `/aws/vendedlogs/states/<ProjectName>-workflow`.
- **DynamoDB console:** the item moves from `PENDING_UPLOAD` to `PROCESSING` to `COMPLETED`.

## API reference

### `POST /uploads`

Request:

```json
{ "filename": "cat.jpg", "contentType": "image/jpeg" }
```

Allowed content types: `image/jpeg`, `image/png`, `image/webp`.

Response `200`:

```json
{
  "imageId": "8c1b0f0e-2f5a-4d0c-9a53-7c1f3b8c9a10",
  "uploadUrl": "https://<bucket>.s3.<region>.amazonaws.com/uploads/...&X-Amz-Signature=...",
  "method": "PUT",
  "headers": { "Content-Type": "image/jpeg" },
  "expiresInSeconds": 300,
  "statusUrl": "/images/8c1b0f0e-2f5a-4d0c-9a53-7c1f3b8c9a10"
}
```

Upload with the same `Content-Type` header the response lists:

```bash
curl -X PUT -H "Content-Type: image/jpeg" --data-binary @cat.jpg "<uploadUrl>"
```

### `GET /images/{imageId}`

| Status | Meaning |
|---|---|
| `PENDING_UPLOAD` | URL issued, file not uploaded yet |
| `PROCESSING` | Upload received, workflow running |
| `COMPLETED` | Done; the response includes `urls.thumbnail` and `urls.fullResolution` |
| `FAILED` | Rejected or failed; `errorType` says why (for example `ValidationError`) |

### DynamoDB item

| Attribute | Description |
|---|---|
| `imageId` (partition key) | UUID |
| `status` | See above (also the GSI partition key) |
| `createdAt`, `updatedAt`, `processedAt` | ISO 8601 timestamps |
| `originalFilename`, `contentType`, `sizeBytes` | Upload details |
| `width`, `height`, `format`, `megapixels` | Extracted metadata (dimensions are after applying EXIF orientation) |
| `camera`, `takenAt` | From EXIF when present |
| `thumbnailKey`, `fullKey` | Keys in the processed bucket |
| `executionArn` | Link to the Step Functions execution |
| `errorType`, `errorCause` | Set when `FAILED` |
| `expiresAt` | TTL for uploads that never happened (removed once the upload arrives) |

## Configuration

Set these with `sam deploy --parameter-overrides Name=Value`.

| Parameter | Default | Description |
|---|---|---|
| `ProjectName` | `image-pipeline` | Prefix for resource names |
| `NotificationEmail` | *(empty)* | Subscribe this address to job events |
| `WatermarkText` | `Serverless Image Pipeline` | Text stamped on the full-resolution image |
| `OutputFormat` | `WEBP` | `WEBP`, `JPEG` or `PNG` |
| `MaxUploadMB` | `20` | Maximum upload size, enforced by the validate step |
| `AllowedOrigin` | `*` | CORS origin for the API and S3 uploads. **Restrict it in production.** |
| `CloudFrontPriceClass` | `PriceClass_100` | Edge locations used |

Image sizes (`THUMBNAIL_MAX_PX = 320`, `FULL_MAX_PX = 1920`, `QUALITY = 85`) are environment variables on the resize function in `template.yaml`.

## Operations: monitoring, failures and redrive

| Situation | What happens |
|---|---|
| Not an image, corrupt, too large or too many pixels | The validate step raises `ValidationError`. The image is marked `FAILED` and SNS is notified. No retries. |
| Transient Lambda or service error | Step Functions retries 3 times with backoff, then fails the image. |
| Dispatcher fails (throttling, bug) | The message returns to the queue after 180 s. After 3 attempts it goes to the DLQ and the alarm fires. |
| Duplicate S3 event | The deterministic execution name makes the second start a no-op. |
| Upload URL issued but never used | DynamoDB TTL removes the `PENDING_UPLOAD` record after 24 hours. |

**Redrive the DLQ** after fixing the cause: in the SQS console open the DLQ and choose **Start DLQ redrive**, or run

```bash
aws sqs start-message-move-task \
  --source-arn <DLQ ARN> \
  --destination-arn <ingest queue ARN>
```

**List failed images:** query the `StatusIndex` index with `status = FAILED`.

## Cost

Everything is pay-per-use, so an idle stack costs almost nothing. For a small project the main items are:

- Step Functions Standard: charged per state transition (about 10 per image)
- Lambda: charged per request and per GB-second (the image functions use 1 GB for a few seconds)
- S3, CloudFront data transfer and DynamoDB on-demand requests: proportional to usage

CloudFront and Lambda have monthly free tiers, so light testing is usually within them. Check current rates on the AWS pricing pages and set up an [AWS Budget](https://console.aws.amazon.com/billing/home#/budgets) alert before you start. **Delete the stack when you are done** (see below).

## Tests

The tests need no AWS account. Image logic runs on real Pillow images, and the Lambda handlers run against mocked AWS clients.

```bash
pip install Pillow pytest
python -m pytest tests -v
```

They cover validation (bad files, decompression bombs, EXIF orientation), resizing (aspect ratio, no upscaling), encoding (all formats, transparency), watermarking, metadata (and that GPS is never returned), the pre-signed URL handler (filename sanitising), the status handler, and the dispatcher (duplicates, URL-encoded keys, partial batch failures).

To validate the template and the state machine before deploying:

```bash
sam validate --lint
```

## Clean up

Buckets must be empty before CloudFormation can delete them:

```bash
SRC=$(aws cloudformation describe-stacks --stack-name serverless-image-pipeline \
  --query "Stacks[0].Outputs[?OutputKey=='SourceBucketName'].OutputValue" --output text)
DST=$(aws cloudformation describe-stacks --stack-name serverless-image-pipeline \
  --query "Stacks[0].Outputs[?OutputKey=='DestinationBucketName'].OutputValue" --output text)
aws s3 rm "s3://$SRC" --recursive
aws s3 rm "s3://$DST" --recursive
sam delete --stack-name serverless-image-pipeline
```

## Learning outcomes

| Outcome | Where to look |
|---|---|
| Event-driven design with S3 notifications and SQS | `SourceBucket.NotificationConfiguration`, `IngestQueue`, `IngestQueuePolicy` in `template.yaml` |
| Why SQS decoupling improves resilience and retries | [Design decisions](#design-decisions), `RedrivePolicy`, `ReportBatchItemFailures`, `src/dispatcher/app.py` |
| Lambda layers for large dependencies | `PillowLayer`, `layers/pillow/requirements.txt` |
| Multi-step orchestration with Step Functions | `statemachine/image_workflow.asl.json` |
| S3 lifecycle policies by storage class | `LifecycleConfiguration` on both buckets, table above |
| CloudFront delivery and cache behaviour | `CloudFrontDistribution`, `CACHE_CONTROL` in `src/processor/handlers.py` |

## Limitations and next steps

- The API is open. Add a Cognito or Lambda authorizer (and AWS WAF in front of CloudFront) before exposing it publicly.
- The watermark is text only. Image watermarks, or Sharp for Node.js, fit into the same `watermark` function.
- Add a custom domain and ACM certificate to CloudFront.
- Add an Amazon Rekognition step to the workflow for content moderation or labelling.
- Use a customer-managed KMS key if your compliance rules require it.
- At very high volume, consider Step Functions Express workflows or batching.

## License

MIT, see [LICENSE](LICENSE).
