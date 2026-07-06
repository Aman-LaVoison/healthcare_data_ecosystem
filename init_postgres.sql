-- Create databases and roles for the HL7-to-FHIR pipeline

-- Audit/Logging database
CREATE DATABASE fhir_audit;

-- Mirth Connect database
CREATE DATABASE mirth;

-- HAPI FHIR database
CREATE DATABASE hapi_fhir;

-- Create users
CREATE USER fhir_user WITH PASSWORD 'changeme';
CREATE USER mirth_user WITH PASSWORD 'changeme';
CREATE USER hapi_user WITH PASSWORD 'changeme';

-- Grant permissions
GRANT ALL PRIVILEGES ON DATABASE fhir_audit TO fhir_user;
GRANT ALL PRIVILEGES ON DATABASE mirth TO mirth_user;
GRANT ALL PRIVILEGES ON DATABASE hapi_fhir TO hapi_user;

-- Connect to fhir_audit and create audit tables
\c fhir_audit

-- HL7 message audit log
CREATE TABLE hl7_messages (
    id SERIAL PRIMARY KEY,
    message_id UUID DEFAULT gen_random_uuid(),
    source_system VARCHAR(255),
    patient_mrn VARCHAR(50),
    message_type VARCHAR(10),
    raw_hl7 TEXT NOT NULL,
    status VARCHAR(20) DEFAULT 'RECEIVED', -- RECEIVED, PROCESSING, CONVERTED, VALIDATED, STORED, ERROR
    error_message TEXT,
    received_at TIMESTAMP DEFAULT NOW(),
    processed_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_hl7_mrn ON hl7_messages(patient_mrn);
CREATE INDEX idx_hl7_status ON hl7_messages(status);
CREATE INDEX idx_hl7_created_at ON hl7_messages(created_at);

-- FHIR Bundle storage (audit trail, not for query)
CREATE TABLE fhir_bundles (
    id SERIAL PRIMARY KEY,
    bundle_id UUID DEFAULT gen_random_uuid(),
    hl7_message_id UUID REFERENCES hl7_messages(message_id) ON DELETE CASCADE,
    patient_mrn VARCHAR(50),
    fhir_bundle_json JSONB NOT NULL,
    validation_status VARCHAR(20) DEFAULT 'PENDING', -- PENDING, VALID, INVALID
    validation_errors TEXT,
    stored_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_fhir_mrn ON fhir_bundles(patient_mrn);
CREATE INDEX idx_fhir_validation_status ON fhir_bundles(validation_status);
CREATE INDEX idx_fhir_bundle_json ON fhir_bundles USING GIN(fhir_bundle_json);

-- Terminology mapping audit (for fuzzy matching results)
CREATE TABLE terminology_mappings (
    id SERIAL PRIMARY KEY,
    source_code VARCHAR(50) NOT NULL,
    source_system VARCHAR(100) NOT NULL,
    target_code VARCHAR(50) NOT NULL,
    target_system VARCHAR(100) NOT NULL, -- LOINC, SNOMED CT, ICD-10
    confidence_score FLOAT DEFAULT 1.0,
    mapping_method VARCHAR(50) DEFAULT 'EXACT', -- EXACT, FUZZY, MANUAL
    created_by VARCHAR(100) DEFAULT 'system',
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_mapping_source ON terminology_mappings(source_code, source_system);
CREATE INDEX idx_mapping_target ON terminology_mappings(target_code, target_system);

-- Conversion errors for debugging
CREATE TABLE conversion_errors (
    id SERIAL PRIMARY KEY,
    hl7_message_id UUID REFERENCES hl7_messages(message_id) ON DELETE CASCADE,
    error_type VARCHAR(100) NOT NULL, -- ParseException, MappingException, BuildException
    error_message TEXT NOT NULL,
    segment_context TEXT, -- Which segment caused the error
    remediation_needed BOOLEAN DEFAULT FALSE,
    remediation_notes TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_errors_status ON conversion_errors(remediation_needed);
CREATE INDEX idx_errors_created_at ON conversion_errors(created_at);

-- Connect to each database and set permissions
\c fhir_audit
GRANT USAGE ON SCHEMA public TO fhir_user;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO fhir_user;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO fhir_user;

\c mirth
-- Mirth handles its own schema creation on first run

\c hapi_fhir
-- HAPI FHIR handles its own schema creation on first run

-- Return to default database
\c postgres
