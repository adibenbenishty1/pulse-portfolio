# Pulse

**Idempotent document uploads, a transactional outbox and worker recovery**

If an upload succeeds but the response is lost, how can a client recover the job ID without creating a second job? Pulse gives each submission a request ID. Clients can recover the original result even when RabbitMQ is unavailable.

This repository presents the code for review. GitHub Actions is disabled. The [workflow definitions](.github/workflows/) show how the server and SDK are tested, built and published.

```mermaid
flowchart TD
    Client["Python SDK / CLI"] -->|Upload with request ID| API["FastAPI"]
    API -->|Look up request ID| DB[("PostgreSQL")]
    API -->|Save on lookup miss| Storage[("Filesystem or S3")]
    API -->|Commit document, job, publication and registration| DB
    API -->|Return request, document and job IDs| Client
    DB -->|Pending publications| Publisher["Outbox publisher"]
    Publisher -->|Publish job ID| Broker["RabbitMQ quorum queue"]
    Broker -.->|Confirm| Publisher
    Publisher -->|Record outcome| DB
    Broker -->|Deliver job| Worker
    Worker -->|Claim job with a processing lease| DB
    Worker -->|Read document| Storage
    Worker -->|Save analysis and job status| DB
    Worker -.->|Acknowledge, requeue or reject| Broker
    API & Publisher & Worker & Broker --> Prometheus
    Prometheus --> Grafana
```

## Recover a lost response

Generate and save a UUIDv4 before the first `POST /documents`. Send it as the `Idempotency-Key` header alongside the multipart `file`. The [Python SDK](packages/client/client.py) accepts this key as `upload_document(path, request_id=key)`. Omitting it starts a new submission, even for identical bytes.

| Client action | Result |
| --- | --- |
| [GET /requests/{request_id}](server/api/api/requests.py) | 200 with the original IDs, or 404 if no committed registration is visible yet |
| Retry with the same key, bytes, filename and effective content type | 201 with the same request, document and job IDs |
| Reuse a committed key with different inputs | 409 Conflict |

A lookup can return 404 while the first upload is still in progress. Reuse the saved key when retrying. The SDK makes one attempt per call.

## Follow an upload

1. The [admission service](server/api/services/documents.py) computes a [fingerprint](server/api/services/idempotency.py) and checks the [registration](server/api/db/registrations.py). A matching replay skips storage. On a miss, the read transaction closes before the file is saved. A single write transaction commits the document, job, pending publication and registration.
2. If two replicas both miss the lookup, the [registration primary key](server/api/models/registration.py) lets only one commit. After rollback, the loser attempts to delete only its own file and checks the winner’s fingerprint. If a commit outcome is uncertain, Pulse retains the file to protect a potentially committed document. Orphaned files can remain.
3. The [publisher](server/api/messaging/jobpublisher.py) polls pending entries oldest first. It records a publication timestamp after RabbitMQ confirms delivery to the broker. A crash between confirmation and the database commit can cause duplicate delivery.
4. The [worker](server/api/worker/consumer.py) claims the job, reads the document and computes text statistics. It commits the analysis and completed status together before acknowledging the message.
5. Clients can retrieve [document metadata](server/api/api/documents.py) and [job status](server/api/api/jobs.py) through the API.

## What if a worker crashes?

If a worker crashes before committing, RabbitMQ can redeliver the message. Once the 60-second default lease expires, another worker can [claim the job](server/api/services/job_processing.py). A takeover increments the attempt number, so the previous worker can no longer commit a result or mark the job failed. Expiry alone still allows the original worker to finish.

If a worker crashes after committing but before acknowledging, the next worker sees the completed job and acknowledges the duplicate. The worker requeues unfinished jobs it cannot claim and retries uncertain database or storage outcomes. A confirmed missing file or invalid input is recorded as a failure and the delivery is rejected.

## Where is work waiting?

The API exposes counters for new admissions, replays, conflicts and races at `/health/metrics`. A losing concurrent attempt counts as a race and either a replay or a conflict. Only a new admission increments `pulse_api_files_saved_total`.

The [Grafana dashboard](helm/pulse/dashboards/pulse-processing.json) separates work waiting for broker confirmation from messages already in RabbitMQ. The [API](server/api/monitoring/metrics.py) measures the pending count and oldest age from PostgreSQL, so both remain visible when the publisher stops. The [publisher](server/api/messaging/metrics.py) counts confirmations and failed attempts. If the broker connection fails before an attempt, the backlog can grow while the failure counter stays flat.

## Build and deployment

| Component | Purpose |
| --- | --- |
| [Server image](server/dockerfile) | Runs the API, publisher, worker and migrations with separate commands. |
| [SDK image](packages/dockerfile) | Builds the Python wheel and source distribution. |
| [Docker Compose](server/compose.yaml) | Runs the processing pipeline locally with PostgreSQL and RabbitMQ. |
| [Helm chart](helm/pulse/) | Defines the Kubernetes workloads, migration job and optional [Prometheus PodMonitors](helm/pulse/templates/podmonitors.yaml). |

**Server 0.7.0 and SDK 0.2.0.** For Helm deployments, build the server image and set `image.repository` and `image.tag` to a location your cluster can pull from.

Use a fresh database for the [initial schema](server/alembic/versions/0001_initial_schema.py). The baseline now includes `registrations`. Alembic skips the change on older databases already stamped `0001_initial`. Back up any existing data before recreating or reconciling the schema. S3 storage requires an explicitly configured bucket.


Use PostgreSQL 18 for the claim query. Before applying [migration 0002](server/alembic/versions/0002_unique_analysis_job.py), resolve any duplicate analyses for a job. The unique constraint rejects duplicates and leaves existing rows intact.

The [Helm broker configuration](helm/pulse/templates/rabbitmq-configmap.yaml) delays returned messages by 10 seconds by default. Restart the broker pod after configuration-only changes. Compose alone does not install this policy, so local requeues may be immediate.
