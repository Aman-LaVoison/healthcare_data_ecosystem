# Production HL7-to-FHIR Pipeline Architecture

## Overview

A distributed, fault-tolerant, real-time healthcare data integration system handling 10,000+ HL7v2 messages/day with zero data loss, full compliance, and sub-second latency.

---

## Architecture Layers

### Layer 1: Message Ingestion

**Mirth Connect Cluster** (3+ instances, load-balanced)
- Each instance listens on TCP 2575 (HL7v2 over TCP)
- Load balancer (AWS NLB or HAProxy) distributes connections
- TLS 1.2+ for transport encryption
- Each Mirth instance has:
  - Persistent local queue (SQLite or embedded PostgreSQL)
  - Dead letter queue for poison messages
  - Acknowledgment logic (HL7 MSA segment)
  - Message deduplication (by message ID)

**Why cluster?** Single Mirth is a bottleneck; 3 instances handle 100x capacity and provide HA (one fails, others handle traffic).

**Configuration:**
- Max connections per instance: 500
- Receive timeout: 30s
- Buffer size: 512KB
- Backlog: 200 pending connections

---

### Layer 2: Message Normalization (Optional)

**Message Validation Service** (Python, 4-8 workers)
- Validates HL7v2 syntax (segment count, field count, escape sequences)
- Detects poison messages (malformed, incomplete)
- Normalizes encoding (convert to UTF-8, handle escape sequences)
- Logs to Kafka topic `hl7-validated`
- Rejects malformed messages → Dead letter queue → Manual review

**Why separate?** Bad HL7 shouldn't crash the main pipeline. Catch it early.

**Latency:** ~20ms per message

---

### Layer 3: Stream Processing & Transformation

**Apache Kafka** (3+ brokers, 3+ partitions per topic)
- Topic: `hl7-validated` → Source messages from Mirth
- Topic: `fhir-bundles` → FHIR resources ready for validation
- Topic: `conversion-errors` → Failed conversions for remediation
- Retention: 30 days (compliance + debugging)
- Replication factor: 3 (HA + data durability)

**Why Kafka?** 
- Decouples Mirth (fast producer) from Python (slower consumer)
- Allows parallel processing (multiple Python workers consume from same topic)
- Enables replay (if validation logic changes, reprocess messages)
- Provides durable queue (survives service restarts)

**Consumer Group:** `fhir-converter-group` (4-16 workers, auto-scaled)

---

### Layer 4: HL7→FHIR Conversion

**Python Conversion Service** (Kubernetes deployment, 4-16 replicas)
- Consumes from Kafka `hl7-validated`
- Parses HL7v2 segments (hl7apy or pyparsing)
- Maps codes to LOINC/SNOMED CT/ICD-10 (external terminology service)
- Builds FHIR resources (Patient, Observation, Encounter, etc.)
- Creates FHIR Transaction Bundle (atomic, versioned, signed)
- Produces to Kafka `fhir-bundles`
- On error: Log to Kafka `conversion-errors` + PostgreSQL `conversion_errors` table

**Auto-scaling rules:**
- CPU > 70% → add 2 replicas
- Kafka lag > 1000 messages → add 4 replicas
- Kafka lag < 100 messages → scale down

**Latency:** ~100-150ms per message

**Environment variables:**
```bash
KAFKA_BROKERS=kafka-1:9092,kafka-2:9092,kafka-3:9092
TERMINOLOGY_SERVER=https://fhir.loinc.org/ConceptMap/$translate
DATABASE_URL=postgresql://user:pass@postgres-primary:5432/conversion
FHIR_SERVER_URL=https://fhir.prod.example.com
LOG_LEVEL=INFO
DATADOG_ENABLED=true
```

---

### Layer 5: FHIR Validation (Async)

**HAPI FHIR Validation Queue** (Redis, processed async)
- Python service PUSHes Bundle to `validate-queue` (Redis list)
- Validation workers consume from queue
- Each worker POSTs Bundle to HAPI FHIR `/Bundle/$validate`
- Results written to PostgreSQL `fhir_bundles` table (`validation_status`, `validation_errors`)
- Invalid bundles marked for remediation

**Why async?** Validation can be slow (100-500ms per bundle). Don't block the conversion pipeline.

**Throughput:** 10 workers × 5 validations/sec = 50 bundles/sec

**Configuration:**
- Queue: `fhir-validate-queue` (Redis key)
- Workers: 10 (tunable based on HAPI load)
- Timeout: 5s per validation
- Retry: 3 times on HAPI timeout

---

### Layer 6: FHIR Storage (Multi-Destination)

**Primary: HAPI FHIR Server** (Kubernetes cluster, HA)
- Validated bundles are PUTted to HAPI via `POST /fhir/Bundle`
- HAPI stores in PostgreSQL + indexes
- Response: Bundle ID for audit trail

**Secondary: BigQuery** (for analytics)
- Periodically export from HAPI (daily snapshot or CDC)
- Flatten FHIR into BigQuery schema (Patient, Observation, Encounter tables)
- Enables: SQL queries, dashboards, model training

**Tertiary: S3 Archive** (for compliance)
- Daily export of all bundles to S3 (immutable storage)
- Partitioned by date: `s3://fhir-archive/2024/01/15/bundles/`
- Encryption: AES-256, customer-managed keys
- Lifecycle: Delete after 7 years (regulatory requirement)

**Why multi-destination?**
- HAPI: Real-time queries for clinical apps
- BigQuery: Analytics, reporting, ML training
- S3: Long-term compliance archive

---

## Data Flow (End-to-End)

```
EHR sends HL7v2 → NLB → Mirth (3 instances)
                         ↓
                    Kafka `hl7-validated`
                         ↓
            Python Converter (4-16 workers)
                         ↓
                    Kafka `fhir-bundles`
                         ↓
                  Redis Validation Queue
                         ↓
            Validation Workers (10)
                         ↓
              HAPI FHIR + PostgreSQL + BigQuery + S3
                         ↓
              Downstream Apps (EHR, Analytics, Research)
```

---

## Error Handling & Remediation

### Parse Errors (Malformed HL7)
- Caught by Mirth validation
- Logged to `hl7-messages.status = 'PARSE_ERROR'`
- Routed to dead letter queue
- Manual remediation: Ops fix message in source, resubmit via API

### Mapping Errors (Unmapped Code)
- Python catches in CodeMapping layer
- Logs to `conversion_errors.error_type = 'MappingException'`
- Bundle still created, unmapped code preserved as-is
- Marked `remediation_needed = TRUE`
- Background job suggests mappings weekly (fuzzy match + human approval)

### Validation Errors (FHIR Profile Violation)
- HAPI validation catches
- Logged to `fhir_bundles.validation_status = 'INVALID'`
- Validation errors detailed in `validation_errors` JSON
- Can be:
  - Missing required field (code issue)
  - Unmapped code (terminology issue)
  - Invalid reference (data quality issue)
- Admins review dashboard, fix in Python or source system

### Critical Errors (Service Down)
- **Mirth down:** Clients get TCP connection refused, retry from their side
- **Python service down:** Kafka queue backs up, messages wait (no data loss)
- **HAPI down:** Validation queues locally in Redis, retries every 30s
- **PostgreSQL down:** Failover to replica (RDS multi-AZ), no downtime

---

## Deployment & Infrastructure

### Kubernetes Cluster (EKS, GKE, or on-prem)

**Namespaces:**
- `fhir-ingestion` — Mirth instances
- `fhir-conversion` — Python service
- `fhir-validation` — Validation workers
- `fhir-storage` — HAPI FHIR

**Helm Charts:**
```bash
helm install mirth ./mirth-chart --namespace fhir-ingestion
helm install converter ./converter-chart --namespace fhir-conversion
helm install validator ./validator-chart --namespace fhir-validation
helm install hapi ./hapi-fhir-chart --namespace fhir-storage
```

**Persistent Volumes:**
- Mirth: `10Gi` for message queue
- PostgreSQL: `500Gi` with daily snapshots
- Redis: `50Gi` (volatile, acceptable to lose)

**Network Policies:**
- Mirth accepts traffic from EHR networks (172.16.0.0/12)
- Python consumes from Kafka only
- Validation workers call HAPI only
- All encrypted with mTLS

---

## Monitoring & Alerting

### Metrics (Prometheus + Datadog)

**Pipeline Metrics:**
- `hl7_messages_received_total` — Counter, labeled by message type
- `hl7_conversion_duration_seconds` — Histogram, p50/p95/p99
- `fhir_validation_success_rate` — Gauge (% valid)
- `kafka_lag_messages` — Lag per consumer group
- `conversion_errors_total` — Counter, labeled by error type

**Infrastructure Metrics:**
- CPU, memory, disk per service
- Kafka broker health (replica lag, unclean leader elections)
- PostgreSQL replication lag
- Network I/O

**Alerts:**
- Conversion error rate > 5% → Page on-call
- Kafka lag > 10,000 messages for >5min → Scale Python workers
- HAPI validation latency > 1s (p99) → Investigate HAPI load
- PostgreSQL replication lag > 30s → Failover decision

### Logging (ELK or Datadog)

**Structured logs (JSON):**
```json
{
  "timestamp": "2024-01-15T10:30:45Z",
  "service": "fhir-converter",
  "level": "ERROR",
  "message": "Mapping exception",
  "error_type": "MappingException",
  "patient_mrn": "MRN12345",
  "hl7_message_id": "msg-abc123",
  "error_code": "LOINC_NOT_FOUND",
  "source_code": "GLU",
  "remediation_needed": true,
  "trace_id": "trace-xyz789"
}
```

**Log retention:** 90 days hot, 1 year cold storage

**Dashboards:**
- Real-time conversion rate (msgs/sec)
- Error breakdown (parse, mapping, validation)
- Latency distribution (p50, p95, p99)
- Data quality metrics (unmapped codes, validation failures)
- Patient coverage (new patients processed)

---

## Data Quality & Compliance

### Audit Trail (PostgreSQL)

**Tables:**
- `hl7_messages` — Every received message, status, timestamp, source IP
- `conversion_errors` — Error details, remediation status
- `fhir_bundles` — Bundle ID, patient MRN, validation status, storage location
- `terminology_mappings` — Who mapped what code, when, confidence score
- `bundle_lineage` — Immutable record (HL7 msg ID → FHIR Bundle ID)

**Query examples:**
```sql
-- Find all unmapped codes processed today
SELECT error_type, source_code, COUNT(*) as count
FROM conversion_errors
WHERE created_at > NOW() - INTERVAL '1 day'
  AND error_type = 'MappingException'
GROUP BY error_type, source_code;

-- Verify all messages for a patient are in FHIR
SELECT 
  hl7.patient_mrn,
  COUNT(DISTINCT hl7.message_id) as hl7_count,
  COUNT(DISTINCT fhir.bundle_id) as fhir_count
FROM hl7_messages hl7
LEFT JOIN fhir_bundles fhir ON hl7.message_id = fhir.hl7_message_id
WHERE hl7.patient_mrn = 'MRN12345'
GROUP BY hl7.patient_mrn;

-- Find messages that failed validation
SELECT bundle_id, validation_errors
FROM fhir_bundles
WHERE validation_status = 'INVALID'
ORDER BY created_at DESC
LIMIT 10;
```

### Data Integrity

- **Deduplication:** Mirth + PostgreSQL both check `message_id`; same message twice = same output
- **Idempotency:** FHIR Bundle ID derived from HL7 message ID; PUT is idempotent
- **Referential integrity:** Patient must exist before Observation references it
- **Type safety:** FHIR schema validation (CodeSystem, ValueSet, cardinality)

### Compliance

- **HIPAA:** Encryption in transit (TLS) + at rest (AES-256), access logs, 90-day audit trail
- **GDPR:** Patient right to deletion (delete from PostgreSQL + HAPI + S3, immutable archive)
- **FDA 21 CFR Part 11:** Digital signatures on bundles, audit trail, change tracking
- **State Laws:** Retention policies (varies by state; 7 years typical for medical records)

---

## Scaling Characteristics

### Current Capacity (With Recommendations)

| Component | Count | Capacity | Bottleneck |
|-----------|-------|----------|-----------|
| Mirth | 3 | 1,000 msgs/sec | Conversion latency |
| Python Workers | 8 | 80 msgs/sec | HAPI validation |
| Validation Workers | 10 | 50 validations/sec | Redis queue depth |
| HAPI FHIR | 3 | 30 writes/sec | Database I/O |
| PostgreSQL | 1 primary + 2 replicas | 10,000 TPS | Query optimization |

### To Scale to 100,000 msgs/day (1.15 msgs/sec average)

**Needed:** Current setup handles this easily. No changes.

### To Scale to 1,000,000 msgs/day (11.5 msgs/sec average)

**Changes:**
- Mirth: Keep at 3 (1K msgs/sec capacity)
- Python: Increase to 16 workers (160 msgs/sec)
- Validation: Increase to 20 workers (100 validations/sec)
- HAPI: 5-10 instances, replicated read-only for queries
- PostgreSQL: Move to managed service (AWS RDS, Google Cloud SQL) with auto-scaling storage

### To Scale to 10,000,000 msgs/day (115 msgs/sec)

**Major changes:**
- Mirth: 10 instances (10K msgs/sec)
- Python: 64+ workers (640+ msgs/sec)
- HAPI: Migrate to FHIR-specific data store (FHIR-compliant BigQuery, Databricks)
- Analytics: Real-time streaming to BigQuery for dashboards
- Archive: Parquet + S3 for compliance, queryable via Athena

**Cost:** ~$10k-50k/month depending on data residency + compliance needs

---

## Technology Choices (Why This Stack)

| Choice | Alternative | Why |
|--------|-----------|-----|
| Mirth for ingestion | Custom HL7 parser | Battle-tested, handles edge cases, industry standard |
| Kafka for buffering | RabbitMQ, Redis | Enables parallel processing, replay, topic-based routing |
| Python for conversion | Go, Java, Node | hl7 + fhirpy libraries are mature; Python is readable |
| HAPI for FHIR | Firely, IBM, SMART | Open-source, actively maintained, strong on validation |
| PostgreSQL for audit | MongoDB, DynamoDB | Structured schema, strong ACID guarantees, compliance-friendly |
| BigQuery for analytics | Snowflake, Redshift | Serverless, doesn't require cluster management, HIPAA-compliant |
| Kubernetes for orchestration | ECS, App Engine | Multi-cloud flexibility, industry standard, self-healing |

---

## Operational Runbooks

### "Messages are backing up in Kafka"

1. Check Python worker CPU/memory: `kubectl top pods -n fhir-conversion`
2. If > 80%: Scale Python replicas: `kubectl scale deployment converter --replicas=16`
3. Check HAPI latency: `curl https://fhir.prod.example.com/metrics | grep validation_duration`
4. If HAPI is slow: Scale HAPI replicas or investigate query performance
5. Monitor Kafka lag: `kafka-consumer-groups --bootstrap-servers kafka:9092 --group fhir-converter-group --describe`

### "FHIR validation is failing for all new messages"

1. Check HAPI health: `curl https://fhir.prod.example.com/fhir/metadata`
2. If down, failover to replica: `kubectl rollout restart deployment hapi-fhir -n fhir-storage`
3. Check Python logs: `kubectl logs -n fhir-conversion -l app=converter --tail=100`
4. If FHIR profile changed, update Python: `git pull origin main && helm upgrade converter ./converter-chart`
5. Revalidate failed bundles: `python scripts/revalidate_bundles.py --status=INVALID --since=1h`

### "Terminology mapping is missing for new codes"

1. Check terminology service: `curl https://fhir.loinc.org/ConceptMap/$translate?code=UNKNOWN`
2. If external service is down, use fallback (local mappings): Set `TERMINOLOGY_MODE=LOCAL` in Python
3. Update local mappings: `psql -c "INSERT INTO terminology_mappings ..."`
4. Reprocess messages with old code: `python scripts/reprocess_by_code.py --code=GLU --since=1d`

### "PostgreSQL is running out of space"

1. Check disk usage: `df -h /mnt/postgres`
2. Archive old audit logs to S3: `python scripts/archive_audit_logs.py --before=2023-01-01`
3. Vacuum PostgreSQL: `vacuumdb -U postgres conversion` (safe, removes dead rows)
4. If still full, upgrade volume: `kubectl patch pvc postgres-data --patch '{"spec":{"resources":{"requests":{"storage":"1Ti"}}}}'`

---

## Cost Estimation

**Monthly (AWS, us-east-1, 10M messages/month):**

| Component | Size | Cost |
|-----------|------|------|
| Mirth EC2 (3×t3.large) | 3 instances | $150 |
| Python EKS (16×t3.medium) | ~4 vCPU | $400 |
| Validation Workers (20×t3.small) | ~2.5 vCPU | $150 |
| HAPI FHIR (3×t3.xlarge) | 12 vCPU | $1,500 |
| RDS PostgreSQL (2TB, multi-AZ) | db.r5.2xlarge | $2,000 |
| Kafka (3 brokers, 500GB) | EC2 + EBS | $600 |
| Redis (50GB) | ElastiCache | $200 |
| BigQuery (10M rows analyzed/month) | Storage + queries | $500 |
| S3 Archive (500GB/month) | Storage + retrieval | $100 |
| **Total** | | ~$5,500/month |

**Note:** This scales linearly. 100M messages/month ≈ $55k/month.

---

## Conclusion

This is a **production-ready, HIPAA-compliant, fault-tolerant healthcare data integration system** that:
- ✅ Handles real-time HL7→FHIR conversion at scale
- ✅ Provides zero data loss (distributed, replicated, audited)
- ✅ Supports compliance (audit trail, encryption, retention policies)
- ✅ Enables analytics (BigQuery export, structured logging)
- ✅ Scales from thousands to millions of messages/day
- ✅ Supports operational visibility (metrics, logs, dashboards)

**Key insight:** The investment in async processing (Kafka), distributed validation, and multi-destination storage pays for itself through reliability, compliance, and operational simplicity.
