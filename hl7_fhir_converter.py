"""
HL7v2 to FHIR Conversion Service
Designed to receive HL7v2 messages from Mirth Connect and output FHIR Bundles.
"""

import json
import logging
from dataclasses import dataclass, asdict
from typing import Optional, Dict, List, Any
from datetime import datetime
from enum import Enum

import hl7
from flask import Flask, request, jsonify
from flask_cors import CORS

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)


# ============================================================================
# Exception Hierarchy (Structured error handling)
# ============================================================================

class HL7ConversionException(Exception):
    """Base exception for all conversion errors."""
    pass


class ParseException(HL7ConversionException):
    """Raised when HL7v2 parsing fails."""
    pass


class MappingException(HL7ConversionException):
    """Raised when terminology mapping fails."""
    pass


class BuildException(HL7ConversionException):
    """Raised when FHIR resource building fails."""
    pass


# ============================================================================
# Terminology Mapping (Stub for fuzzy matching / external lookup)
# ============================================================================

class CodeMapping:
    """Simple code mapping service. In production, this connects to a terminology server."""
    
    # Stub lookups - in production, these come from a database or FHIR ConceptMap
    LOINC_MAP = {
        "001": "2951-2",  # Sodium level
        "002": "2823-3",  # Potassium level
        "003": "2951-2",  # etc.
    }
    
    SNOMED_MAP = {
        "F": "248153007",  # Male
        "M": "248152002",  # Female
    }
    
    ICD10_MAP = {
        "I10": "I10",      # Essential hypertension
        "E11": "E11.9",    # Type 2 diabetes
    }
    
    @staticmethod
    def map_loinc(lab_code: str) -> Optional[str]:
        """Map local lab code to LOINC."""
        return CodeMapping.LOINC_MAP.get(lab_code)
    
    @staticmethod
    def map_gender(hl7_gender: str) -> Optional[str]:
        """Map HL7v2 gender code to SNOMED CT."""
        return CodeMapping.SNOMED_MAP.get(hl7_gender)
    
    @staticmethod
    def map_icd10(local_code: str) -> Optional[str]:
        """Map local diagnosis code to ICD-10."""
        return CodeMapping.ICD10_MAP.get(local_code)


# ============================================================================
# HL7v2 Parsing & Extraction
# ============================================================================

@dataclass
class PatientDemographics:
    """Parsed patient demographics from PID segment."""
    mrn: str
    first_name: str
    last_name: str
    dob: Optional[str] = None
    gender: Optional[str] = None
    
    def to_fhir_name(self) -> Dict[str, Any]:
        """Convert to FHIR HumanName."""
        return {
            "use": "official",
            "family": self.last_name,
            "given": [self.first_name]
        }
    
    def to_fhir_gender(self) -> Optional[str]:
        """Map to FHIR administrative-gender code."""
        if not self.gender:
            return None
        gender_map = {"M": "male", "F": "female", "O": "other", "U": "unknown"}
        return gender_map.get(self.gender, "unknown")


@dataclass
class LabResult:
    """Parsed lab result from OBX segment."""
    test_code: str
    test_name: str
    result_value: str
    units: Optional[str] = None
    reference_range: Optional[str] = None
    observation_datetime: Optional[str] = None
    

class HL7Parser:
    """HL7v2 message parser."""
    
    @staticmethod
    def parse_message(hl7_string: str) -> List[List[List[str]]]:
        """
        Parse raw HL7v2 message string into segments.
        Uses the hl7 library (simple, fast).
        """
        try:
            # hl7 library expects pipe-delimited messages without MSH field separator
            message = hl7.parse(hl7_string)
            return message
        except Exception as e:
            raise ParseException(f"Failed to parse HL7v2 message: {e}")
    
    @staticmethod
    def extract_demographics(message: List[List[List[str]]]) -> PatientDemographics:
        """Extract patient demographics from PID segment."""
        try:
            for segment in message:
                if segment[0][0] == "PID":  # Patient Identification
                    # PID.3 = Patient ID
                    mrn = segment[3][0] if len(segment) > 3 else "UNKNOWN"
                    # PID.5 = Patient Name (family^given^middle^prefix^suffix)
                    name_parts = segment[5][0].split("^") if len(segment) > 5 else ["", ""]
                    last_name = name_parts[0] if name_parts else "UNKNOWN"
                    first_name = name_parts[1] if len(name_parts) > 1 else "UNKNOWN"
                    # PID.7 = Date of Birth
                    dob = segment[7][0] if len(segment) > 7 else None
                    # PID.8 = Gender
                    gender = segment[8][0] if len(segment) > 8 else None
                    
                    return PatientDemographics(
                        mrn=mrn,
                        first_name=first_name,
                        last_name=last_name,
                        dob=dob,
                        gender=gender
                    )
            raise ParseException("No PID segment found in HL7v2 message")
        except ParseException:
            raise
        except Exception as e:
            raise ParseException(f"Failed to extract demographics: {e}")
    
    @staticmethod
    def extract_lab_results(message: List[List[List[str]]]) -> List[LabResult]:
        """Extract lab results from OBX segments."""
        results = []
        try:
            for segment in message:
                if segment[0][0] == "OBX":  # Observation
                    # OBX.3 = Observation ID (test code)
                    test_code = segment[3][0] if len(segment) > 3 else "UNKNOWN"
                    # OBX.5 = Observation Value
                    result_value = segment[5][0] if len(segment) > 5 else ""
                    # OBX.6 = Units
                    units = segment[6][0] if len(segment) > 6 else None
                    # OBX.7 = Reference Range
                    ref_range = segment[7][0] if len(segment) > 7 else None
                    # OBX.14 = Date/Time of the Observation
                    obs_datetime = segment[14][0] if len(segment) > 14 else None
                    
                    result = LabResult(
                        test_code=test_code,
                        test_name=f"Lab Test {test_code}",
                        result_value=result_value,
                        units=units,
                        reference_range=ref_range,
                        observation_datetime=obs_datetime
                    )
                    results.append(result)
            return results
        except Exception as e:
            logger.warning(f"Failed to extract lab results: {e}")
            return []


# ============================================================================
# FHIR Resource Building
# ============================================================================

class FHIRBuilder:
    """FHIR resource builder."""
    
    @staticmethod
    def build_patient(demographics: PatientDemographics) -> Dict[str, Any]:
        """Build a FHIR Patient resource."""
        try:
            patient = {
                "resourceType": "Patient",
                "identifier": [
                    {
                        "type": {
                            "coding": [{
                                "system": "http://terminology.hl7.org/CodeSystem/v2-0203",
                                "code": "MR",
                                "display": "Medical Record Number"
                            }]
                        },
                        "system": "urn:mrn",
                        "value": demographics.mrn
                    }
                ],
                "name": [demographics.to_fhir_name()],
            }
            
            if demographics.dob:
                patient["birthDate"] = demographics.dob
            
            if demographics.gender:
                gender = demographics.to_fhir_gender()
                if gender:
                    patient["gender"] = gender
            
            return patient
        except Exception as e:
            raise BuildException(f"Failed to build Patient resource: {e}")
    
    @staticmethod
    def build_observation(lab_result: LabResult, patient_id: str) -> Dict[str, Any]:
        """Build a FHIR Observation resource for a lab result."""
        try:
            # Map local test code to LOINC
            loinc_code = CodeMapping.map_loinc(lab_result.test_code) or lab_result.test_code
            
            observation = {
                "resourceType": "Observation",
                "status": "final",
                "code": {
                    "coding": [{
                        "system": "http://loinc.org",
                        "code": loinc_code,
                        "display": lab_result.test_name
                    }]
                },
                "subject": {
                    "reference": f"Patient/{patient_id}"
                },
                "valueQuantity": {
                    "value": float(lab_result.result_value) if lab_result.result_value else None,
                    "unit": lab_result.units or "unknown"
                }
            }
            
            if lab_result.observation_datetime:
                observation["effectiveDateTime"] = lab_result.observation_datetime
            
            if lab_result.reference_range:
                observation["referenceRange"] = [{
                    "text": lab_result.reference_range
                }]
            
            return observation
        except Exception as e:
            raise BuildException(f"Failed to build Observation resource: {e}")
    
    @staticmethod
    def build_bundle(patient: Dict[str, Any], observations: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Build a FHIR Transaction Bundle."""
        try:
            bundle = {
                "resourceType": "Bundle",
                "type": "transaction",
                "entry": [
                    {
                        "resource": patient,
                        "request": {
                            "method": "PUT",
                            "url": f"Patient/{patient.get('identifier', [{}])[0].get('value', 'unknown')}"
                        }
                    }
                ]
            }
            
            for obs in observations:
                bundle["entry"].append({
                    "resource": obs,
                    "request": {
                        "method": "POST",
                        "url": "Observation"
                    }
                })
            
            return bundle
        except Exception as e:
            raise BuildException(f"Failed to build FHIR Bundle: {e}")


# ============================================================================
# Flask Routes
# ============================================================================

@app.route("/health", methods=["GET"])
def health():
    """Health check endpoint."""
    return jsonify({"status": "ok"}), 200


@app.route("/convert", methods=["POST"])
def convert_hl7_to_fhir():
    """
    Convert HL7v2 message to FHIR Bundle.
    
    POST body: raw HL7v2 message (text/plain) or JSON {"hl7_message": "..."}
    Response: FHIR Bundle (JSON)
    """
    try:
        # Get HL7v2 message from request
        if request.content_type == "application/json":
            data = request.get_json()
            hl7_message = data.get("hl7_message", "")
        else:
            hl7_message = request.get_data(as_text=True)
        
        if not hl7_message:
            return jsonify({"error": "No HL7 message provided"}), 400
        
        # Parse HL7v2
        parsed = HL7Parser.parse_message(hl7_message)
        logger.info(f"Parsed HL7v2 message with {len(parsed)} segments")
        
        # Extract demographics and lab results
        demographics = HL7Parser.extract_demographics(parsed)
        lab_results = HL7Parser.extract_lab_results(parsed)
        logger.info(f"Extracted patient {demographics.mrn} with {len(lab_results)} lab results")
        
        # Build FHIR resources
        patient = FHIRBuilder.build_patient(demographics)
        observations = [
            FHIRBuilder.build_observation(result, demographics.mrn) 
            for result in lab_results
        ]
        
        # Build transaction bundle
        bundle = FHIRBuilder.build_bundle(patient, observations)
        
        return jsonify(bundle), 200
    
    except ParseException as e:
        logger.error(f"Parse error: {e}")
        return jsonify({"error": str(e), "type": "ParseException"}), 400
    
    except MappingException as e:
        logger.error(f"Mapping error: {e}")
        return jsonify({"error": str(e), "type": "MappingException"}), 422
    
    except BuildException as e:
        logger.error(f"Build error: {e}")
        return jsonify({"error": str(e), "type": "BuildException"}), 500
    
    except Exception as e:
        logger.exception(f"Unexpected error: {e}")
        return jsonify({"error": str(e), "type": "UnknownException"}), 500


@app.route("/validate", methods=["POST"])
def validate_fhir():
    """
    Validate a FHIR Bundle against profiles.
    In production, this posts to a HAPI FHIR server's $validate endpoint.
    """
    try:
        bundle = request.get_json()
        
        # TODO: POST to HAPI FHIR server at /fhir/Bundle/$validate
        # For now, basic structural validation
        if bundle.get("resourceType") != "Bundle":
            return jsonify({"valid": False, "errors": ["Not a Bundle"]}), 400
        
        return jsonify({"valid": True, "errors": []}), 200
    
    except Exception as e:
        logger.exception(f"Validation error: {e}")
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    # Development server
    app.run(host="0.0.0.0", port=5000, debug=True)
