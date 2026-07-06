
# HL7v2 to FHIR Conversion Pipeline: Implementation Guide

## Overview

This pipeline ingests HL7v2 messages from clinical systems (EHRs, labs, imaging), converts them to FHIR format, validates them against FHIR profiles, and stores them in a FHIR-compliant repository.

**Architecture:**
1. **Mirth Connect** — HL7v2 message receiver & router (TCP 2575)
2. **Python Service** — Parsing, mapping, FHIR resource building (Flask API on port 5000)
3. **HAPI FHIR Server** — FHIR validation & repository (port 8080)
4. **PostgreSQL** — Audit logs, error tracking, terminology mapping (port 5432)

---

## Quick Start (Docker)

### Prerequisites
- Docker & Docker Compose installed
- 8GB+ RAM available
- Ports 2575, 5000, 8080, 5432 available

### 1. Start the Stack

```bash
# Clone/prepare files
mkdir hl7-fhir-pipeline && cd hl7-fhir-pipeline

# Copy all files created above:
# - docker-compose.yml
# - hl7_fhir_converter.py
# - Dockerfile.converter
# - requirements.txt
# - mirth_adt_channel.xml
# - init_postgres.sql

# Launch all services
docker-compose up -d

# Wait 30 seconds for services to stabilize
sleep 30

# Check health
docker-compose ps
docker logs fhir-converter
docker logs hapi-fhir-server
```

### 2. Verify Connectivity

```bash
# Check Python service
curl -X GET http://localhost:5000/health
# Expected: {"status": "ok"}

# Check HAPI FHIR
curl -X GET http://localhost:8081/fhir/metadata
# Expected: FHIR CapabilityStatement (large JSON)

# Check Mirth (via admin console)
# Open browser: http://localhost:8080
# Login: admin / admin
```

---

## Configuration

### 1. Mirth Connect Setup

#### Option A: Use XML Channel (Automated)
The `docker-compose.yml` mounts `mirth_adt_channel.xml` — it will auto-import on startup.

#### Option B: Manual Import via Admin Console

1. **Open Mirth Admin Console** → `http://localhost:8080`
2. Login: `admin` / `admin`
3. Go to **Channels** → **Import Channel**
4. Select `mirth_adt_channel.xml`
5. **Deploy Channel** (green button)

#### Configuration Checklist

- [ ] Channel name: `ADT to FHIR Converter`
- [ ] Source: TCP listener on `0.0.0.0:2575`
- [ ] Protocol: HL7v2
- [ ] Destination 1: HTTP POST to `http://python-converter:5000/convert`
- [ ] Destination 2 (optional): PostgreSQL for audit logging
- [ ] Enable acknowledgment (MSA segment)

### 2. Python Service Configuration

#### Environment Variables (in docker-compose.yml or .env)

```bash
FHIR_SERVER_URL=http://hapi-fhir:8080/fhir
DATABASE_URL=postgresql://fhir_user:changeme@postgres:5432/fhir_audit
LOG_LEVEL=INFO
TERMINOLOGY_MODE=FUZZY  # or EXACT, MANUAL
```

#### Terminology Mapping Setup

The service includes a stub `CodeMapping` class for HL7→FHIR code translation:

**Extend it for your needs:**

1. **Static lookups** (current approach):
   ```python
   LOINC_MAP = {
       "001": "2951-2",  # Your code → LOINC code
   }
   ```

2. **Database-backed** (recommended for production):
   ```python
   # Query terminology_mappings table instead of hardcoded dict
   def map_loinc(lab_code):
       return db.query(TerminologyMapping).filter(
           TerminologyMapping.source_code == lab_code,
           TerminologyMapping.source_system == "LOCAL"
       ).first().target_code
   ```

3. **External FHIR ConceptMap** (advanced):
   ```python
   # Call FHIR terminology service to map codes
   def map_loinc(lab_code):
       response = requests.post(
           f"{FHIR_SERVER}/ConceptMap/$translate",
           json={"code": lab_code, "system": "urn:local"}
       )
       return response.json()['parameter'][0]['valueCode']
   ```

**Populate the database:**
```sql
-- Insert known mappings
INSERT INTO terminology_mappings 
  (source_code, source_system, target_code, target_system, mapping_method) 
VALUES 
  ('001', 'LOCAL_LAB', '2951-2', 'LOINC', 'EXACT'),
  ('GLU', 'EHR_ABC', '2345-7', 'LOINC', 'EXACT');
```

### 3. HAPI FHIR Configuration

**Validation Profiles** — By default, HAPI validates against base FHIR R4. To enforce stricter profiles (e.g., US Core):

1. Upload profile to HAPI:
   ```bash
   curl -X POST http://localhost:8081/fhir/StructureDefinition \
     -H "Content-Type: application/fhir+json" \
     -d @us-core-patient.json
   ```

2. Configure Mirth to request validation:
   ```javascript
   // In the Python service (hl7_fhir_converter.py)
   # POST to HAPI's $validate endpoint
   response = requests.post(
       f"{FHIR_SERVER_URL}/Bundle/$validate",
       json=bundle,
       params={"profile": "http://hl7.org/fhir/us/core/StructureDefinition/us-core-patient"}
   )
   ```

---

## Testing & Validation

### 1. Send a Test HL7v2 Message

```bash
# Create a sample ADT message
cat > sample_adt.hl7 << 'EOF'
MSH|^~\&|SENDING_APP|SENDING_FAC|RECEIVING_APP|RECEIVING_FAC|20231215120000||ADT^A01|MSG00001|P|2.5|
EVN|A01|20231215120000|20231215120000|USER^TestUser|
PID|1||MRN12345^^^HOSPITAL||Doe^John^Michael||19800115|M|||123 Main St^^Portland^OR^97201||555-1234|
PV1|1|I|BED^1^ROOM^1|H|||||DOCTOR^AttendingDoctor|
OBX|1|NM|001^Sodium||140|mmol/L|135-145|N|||F|
OBX|2|NM|002^Potassium||4.5|mmol/L|3.5-5.0|N|||F|
EOF

# Send to Mirth (via netcat or custom tool)
nc localhost 2575 < sample_adt.hl7

# Or use a Python script
python3 << 'PYEOF'
import socket
with open("sample_adt.hl7") as f:
    hl7_msg = f.read()
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.connect(("localhost", 2575))
sock.send(hl7_msg.encode())
response = sock.recv(1024)
print("ACK:", response.decode())
sock.close()
PYEOF
```

### 2. Verify Conversion

```bash
# Check Python service logs
docker logs fhir-converter -f

# Expected output:
# INFO: Parsed HL7v2 message with 6 segments
# INFO: Extracted patient MRN12345 with 2 lab results

# Test the /convert endpoint directly
curl -X POST http://localhost:5000/convert \
  -H "Content-Type: text/plain" \
  --data-binary @sample_adt.hl7 | jq .

# Expected response: FHIR Bundle with Patient + Observation resources
```

### 3. Verify FHIR Validation

```bash
# Check if Bundle was validated by HAPI
curl -X GET "http://localhost:8081/fhir/Bundle" \
  -H "Accept: application/fhir+json" | jq '.entry[0]'

# Manually validate a bundle
curl -X POST "http://localhost:8081/fhir/Bundle/\$validate" \
  -H "Content-Type: application/fhir+json" \
  -d @fhir_bundle.json
```

### 4. Check Audit Logs

```bash
# Connect to PostgreSQL
docker exec -it fhir-postgres psql -U fhir_user -d fhir_audit

-- Query what was received
SELECT patient_mrn, status, created_at FROM hl7_messages LIMIT 5;

-- Check for errors
SELECT error_type, error_message FROM conversion_errors LIMIT 5;

-- Check FHIR bundles
SELECT patient_mrn, validation_status FROM fhir_bundles LIMIT 5;
```

---

## Production Considerations

### 1. Security

- **TLS for Mirth**: Enable `use_tls: true` in channel config; provide certificates
- **Authentication**: Use API keys or OAuth2 for Python service
- **Database**: Change default passwords (`changeme`)
- **Network**: Run on private VPC; restrict inbound to authorized EHRs

```bash
# Example: Mirth with TLS
# In mirth_adt_channel.xml, set:
<useSSL>true</useSSL>
<certificatePath>/path/to/cert.pem</certificatePath>
```

### 2. Scaling

- **Mirth**: Run multiple instances behind a load balancer (TCP 2575)
- **Python**: Use `gunicorn --workers 8` for concurrent conversions
- **HAPI**: Deploy to cluster (Kubernetes recommended)
- **PostgreSQL**: Replicate for HA; archive old audit logs to S3

### 3. Error Handling & Remediation

Messages that fail conversion are logged with details:

```python
# In hl7_fhir_converter.py exception handlers
except ParseException as e:
    # Log error + save to conversion_errors table
    db.query(ConversionError).insert({
        "hl7_message_id": msg_id,
        "error_type": "ParseException",
        "error_message": str(e),
        "remediation_needed": True
    })
    # Return 400 to Mirth; Mirth retries or queues for manual review
    return {"error": str(e)}, 400
```

**Remediation workflow:**
1. Admins query `conversion_errors` table for `remediation_needed = TRUE`
2. Review error, update mapping or fix message in source
3. Resubmit via `/convert` endpoint
4. Mark remediation_needed = FALSE once resolved

### 4. Monitoring & Alerting

Add Prometheus metrics:

```python
from prometheus_client import Counter, Histogram, generate_latest

parse_errors = Counter('hl7_parse_errors_total', 'Total parse errors')
conversion_duration = Histogram('hl7_conversion_seconds', 'Conversion duration')

@app.route('/metrics')
def metrics():
    return generate_latest()
```

Scrape with Prometheus; alert if error rate > 5% or latency > 5s.

---

## HL7v2 Message Types Supported

The Mirth channel currently handles:
- **ADT^A01** — Patient Admit
- **ADT^A03** — Patient Discharge
- **ADT^A05** — Pre-Admit
- **ORM^O01** — Order
- **ORU^R01** — Lab Result

To add more:
1. Create new Mirth channel for each message type
2. Extend `HL7Parser` in Python service to extract relevant segments

Example (ORU/lab results):
```python
# In hl7_fhir_converter.py
@staticmethod
def extract_lab_results(message):
    # OBX segments contain lab values
    # Map test codes to LOINC
    # Build Observation resources
```

---

## Troubleshooting

### Issue: "Connection refused" from Mirth to Python

```
Check:
1. Is Python service running? docker ps
2. Can you curl it? curl http://python-converter:5000/health
3. Network mode? Check docker-compose networks
```

### Issue: "Parse error: No PID segment found"

```
Mirth sent malformed HL7. Check:
1. Mirth logs: docker logs mirth-connect
2. Is the source sending HL7v2 (not v3 or something else)?
3. Message format — PID is mandatory
```

### Issue: "Validation failed: Missing required element"

```
FHIR profile is stricter than your message. Fix in Python service:
1. Ensure all required fields are extracted from HL7
2. Or adjust profile strictness in HAPI config
3. Check /terminology_maps for missing code mappings
```

---

## Next Steps

### Short term
1. Populate `terminology_mappings` with your facility's code sets
2. Test with real HL7 messages from your EHRs
3. Set up daily backup of PostgreSQL audit database
4. Configure alerting for conversion errors

### Medium term
1. Implement FuzzyMatchBackend for code mapping (you mentioned this)
2. Add support for more message types (ADT, ORM, ORU variants)
3. Build admin dashboard to visualize conversion rates & errors
4. Set up FHIR subscription triggers for downstream apps

### Long term
1. Migrate FHIR store to production DB (BigQuery, FHIR-specific store)
2. Add differential privacy for training (Opacus/DP-SGD) if needed for MIMIC-IV
3. Integrate with OpenMRS or Epic FHIR export
4. Build analytics layer (Looker, Superset) on top of stored FHIR resources

---

## References

- [HL7v2 Standard](https://www.hl7.org/implement/standards/product_brief.cfm?product_id=185)
- [FHIR R4 Specification](https://www.hl7.org/fhir/r4/)
- [Mirth Connect Documentation](https://www.nextgen.com/products-and-services/mirth-connect)
- [HAPI FHIR Server](https://hapifhir.io/)
- [US Core FHIR Profiles](https://www.hl7.org/fhir/us/core/)

---

**Questions?** Reach out with specific HL7 segments or FHIR mapping edge cases.
