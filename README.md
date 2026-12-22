# Pulse

**Asynchronous document processing with a transactional outbox**

Upload a document and get a job ID even when RabbitMQ is unavailable. The API saves the document and records the work in PostgreSQL. A separate publisher delivers pending jobs to RabbitMQ when the broker is available.

This repository presents the code for review. GitHub Actions is disabled. The [workflow definitions](.github/workflows/) show how the server and SDK are tested, built and published.

```mermaid
flowchart TD
    Client["Python SDK / CLI"] --> API["FastAPI"]
    API -->|Save document| Storage[("Filesystem or S3")]
    API -->|Register document, job and publication| DB[("PostgreSQL")]
    DB -->|Pending publications| Publisher["Outbox publisher"]
    Publisher -->|Publish job ID| Broker["RabbitMQ quorum queue"]
    Broker -.->|Confirm| Publisher
    Publisher -->|Record outcome| DB
    Broker -->|Deliver job| Worker
    Worker -->|Read document| Storage
    Worker -->|Save analysis and job status| DB
    Worker -.->|Acknowledge| Broker
    API & Publisher & Worker & Broker --> Prometheus
    Prometheus --> Grafana
```

## Follow an upload

1. The [registration service](server/api/services/documents.py) saves the bytes, then creates the document, job and outbox entry in one database transaction. If registration fails, it attempts to remove the stored file.
2. The [publisher](server/api/messaging/jobpublisher.py) polls pending entries oldest first. It records a publication timestamp after RabbitMQ confirms delivery to the broker. A crash between confirmation and the database commit can cause duplicate delivery.
3. The [worker](server/api/worker/main.py) reads the document, computes text statistics and commits the result before acknowledging the message. On a processing error it records the failure and rejects the delivery without requeuing it.
4. Clients can retrieve [document metadata](server/api/api/documents.py) and [job status](server/api/api/jobs.py) through the API.

## Where is work waiting?

The [Grafana dashboard](helm/pulse/dashboards/pulse-processing.json) separates work waiting for broker confirmation from messages already in RabbitMQ. The [API](server/api/monitoring/metrics.py) measures the pending count and oldest age from PostgreSQL, so both remain visible when the publisher stops. The [publisher](server/api/messaging/metrics.py) counts confirmations and failed attempts. If the broker connection fails before an attempt, the backlog can grow while the failure counter stays flat.

## Build and deployment

| Component | Purpose |
| --- | --- |
| [Server image](server/dockerfile) | Runs the API, publisher, worker and migrations with separate commands. |
| [SDK image](packages/dockerfile) | Builds the Python wheel and source distribution. |
| [Docker Compose](server/compose.yaml) | Runs the processing pipeline locally with PostgreSQL and RabbitMQ. |
| [Helm chart](helm/pulse/) | Defines the Kubernetes workloads, migration job and optional [Prometheus PodMonitors](helm/pulse/templates/podmonitors.yaml). |

This snapshot includes a fresh [initial schema](server/alembic/versions/0001_initial_schema.py). It does not provide an upgrade path from the older portfolio schema. S3 storage requires an explicitly configured bucket.
