"""Pydantic models for the payloads Orderly sends to and reads from the EMR."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from orderly import codes


def utc_now() -> datetime:
    """Current time in UTC, truncated to whole seconds (FHIR-friendly)."""
    return datetime.now(UTC).replace(microsecond=0)


class Coding(BaseModel):
    system: str
    code: str
    display: str | None = None


class Identifier(BaseModel):
    system: str
    value: str


class OrderRequest(BaseModel):
    """What the agent wants to order. Defaults describe the demo MRI order."""

    patient_id: str = Field(description="FHIR logical id of the Patient")
    code: Coding = Coding(
        system=codes.CPT_SYSTEM,
        code=codes.CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST,
        display=codes.CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST_DISPLAY,
    )
    body_site: Coding = Coding(
        system=codes.SNOMED_SYSTEM,
        code=codes.SNOMED_LEFT_KNEE,
        display=codes.SNOMED_LEFT_KNEE_DISPLAY,
    )
    authored_on: datetime = Field(default_factory=utc_now)
    identifiers: list[Identifier] = Field(default_factory=list)

    def to_fhir(self) -> dict[str, Any]:
        """Render as an R4 ServiceRequest resource."""
        resource: dict[str, Any] = {
            "resourceType": "ServiceRequest",
            "status": "active",
            "intent": "order",
            "subject": {"reference": f"Patient/{self.patient_id}"},
            "code": {"coding": [self.code.model_dump(exclude_none=True)]},
            "bodySite": [{"coding": [self.body_site.model_dump(exclude_none=True)]}],
            "authoredOn": self.authored_on.isoformat(),
        }
        if self.identifiers:
            resource["identifier"] = [i.model_dump() for i in self.identifiers]
        return resource


class ServiceRequestRecord(BaseModel):
    """A ServiceRequest as read back from the EMR, flattened for matching."""

    id: str
    status: str
    patient_id: str | None
    codes: list[Coding]
    body_sites: list[Coding]
    authored_on: datetime | None
    identifiers: list[Identifier]
    last_updated: datetime | None
    raw: dict[str, Any] = Field(repr=False)

    @classmethod
    def from_fhir(cls, resource: dict[str, Any]) -> ServiceRequestRecord:
        subject = resource.get("subject", {}).get("reference", "")
        patient_id = subject.split("/", 1)[1] if subject.startswith("Patient/") else None
        authored = resource.get("authoredOn")
        last_updated = resource.get("meta", {}).get("lastUpdated")
        return cls(
            id=resource["id"],
            status=resource.get("status", ""),
            patient_id=patient_id,
            codes=[Coding(**c) for c in resource.get("code", {}).get("coding", [])],
            body_sites=[
                Coding(**c) for bs in resource.get("bodySite", []) for c in bs.get("coding", [])
            ],
            authored_on=datetime.fromisoformat(authored) if authored else None,
            identifiers=[Identifier(**i) for i in resource.get("identifier", []) if "value" in i],
            last_updated=datetime.fromisoformat(last_updated) if last_updated else None,
            raw=resource,
        )

    def identifier(self, system: str) -> str | None:
        return next((i.value for i in self.identifiers if i.system == system), None)


class PatientRecord(BaseModel):
    id: str
    name: str
    mrn: str | None


class NotificationRequest(BaseModel):
    """A message to the patient about an order: an R4 Communication."""

    patient_id: str
    service_request_id: str
    text: str = "Your MRI of the left knee has been ordered. We will contact you to schedule it."
    sent: datetime = Field(default_factory=utc_now)
    identifiers: list[Identifier] = Field(default_factory=list)

    def to_fhir(self) -> dict[str, Any]:
        patient = {"reference": f"Patient/{self.patient_id}"}
        return {
            "resourceType": "Communication",
            "status": "completed",
            "subject": patient,
            "recipient": [patient],
            "about": [{"reference": f"ServiceRequest/{self.service_request_id}"}],
            "sent": self.sent.isoformat(),
            "payload": [{"contentString": self.text}],
            **({"identifier": [i.model_dump() for i in self.identifiers]} if self.identifiers else {}),
        }


class CommunicationRecord(BaseModel):
    id: str
    patient_id: str | None
    about: list[str]  # references, e.g. "ServiceRequest/123"
    identifiers: list[Identifier] = Field(default_factory=list)
    raw: dict[str, Any] = Field(repr=False)

    @classmethod
    def from_fhir(cls, resource: dict[str, Any]) -> CommunicationRecord:
        subject = resource.get("subject", {}).get("reference", "")
        return cls(
            id=resource["id"],
            patient_id=subject.split("/", 1)[1] if subject.startswith("Patient/") else None,
            about=[a["reference"] for a in resource.get("about", []) if "reference" in a],
            identifiers=[Identifier(**i) for i in resource.get("identifier", []) if "value" in i],
            raw=resource,
        )
