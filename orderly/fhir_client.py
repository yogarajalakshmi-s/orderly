"""A tiny FHIR R4 client: just what Orderly needs (Patients and ServiceRequests).

Network errors (timeouts, dropped connections) are deliberately NOT caught here: the
caller must decide what an unknown outcome means. Non-2xx responses raise FhirError.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Protocol

import httpx

from orderly import codes
from orderly.models import (
    Coding,
    CommunicationRecord,
    NotificationRequest,
    OrderRequest,
    PatientRecord,
    ServiceRequestRecord,
)

DEFAULT_BASE_URL = os.environ.get("ORDERLY_FHIR_BASE_URL", "http://localhost:8080/fhir")
FHIR_JSON = "application/fhir+json"


class FhirError(Exception):
    """The server answered, but not with success."""

    def __init__(self, status_code: int, body: Any) -> None:
        super().__init__(f"FHIR server returned {status_code}: {body}")
        self.status_code = status_code
        self.body = body


class OrderAdapter(Protocol):
    """The EMR operations Orderly relies on. A browser or vendor-API adapter would
    implement the same interface."""

    def create_service_request(self, order: OrderRequest) -> ServiceRequestRecord: ...

    def search_service_requests(
        self,
        *,
        identifier: tuple[str, str] | None = None,
        patient_id: str | None = None,
        code: Coding | None = None,
        authored_from: datetime | None = None,
        authored_to: datetime | None = None,
    ) -> list[ServiceRequestRecord]: ...


class FhirClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 10.0,
        http: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(
            timeout=timeout,
            headers={"Accept": FHIR_JSON, "Content-Type": FHIR_JSON},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FhirClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- low level -------------------------------------------------------------

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _check(self, resp: httpx.Response) -> dict[str, Any]:
        if resp.is_success:
            return resp.json() if resp.content else {}
        try:
            body: Any = resp.json()
        except ValueError:
            body = resp.text
        raise FhirError(resp.status_code, body)

    def _search(self, resource_type: str, params: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Run a search and follow `next` links until all pages are read."""
        resp = self._http.get(self._url(resource_type), params=params)
        resources: list[dict[str, Any]] = []
        while True:
            bundle = self._check(resp)
            resources += [
                e["resource"]
                for e in bundle.get("entry", [])
                if e.get("search", {}).get("mode", "match") == "match"
            ]
            next_url = next(
                (link["url"] for link in bundle.get("link", []) if link["relation"] == "next"),
                None,
            )
            if not next_url:
                return resources
            resp = self._http.get(next_url)

    def ping(self) -> bool:
        """True if the server answers its CapabilityStatement."""
        try:
            return self._http.get(self._url("metadata"), timeout=5.0).is_success
        except httpx.HTTPError:
            return False

    # ---- patients --------------------------------------------------------------

    def ensure_patient(self, mrn: str, given: str, family: str, gender: str, birth_date: str) -> PatientRecord:
        """Create the patient unless one with this MRN already exists (conditional create)."""
        resource = {
            "resourceType": "Patient",
            "identifier": [{"system": codes.SYNTHETIC_MRN_SYSTEM, "value": mrn}],
            "name": [{"use": "official", "family": family, "given": [given]}],
            "gender": gender,
            "birthDate": birth_date,
        }
        resp = self._http.post(
            self._url("Patient"),
            json=resource,
            headers={
                "If-None-Exist": f"identifier={codes.SYNTHETIC_MRN_SYSTEM}|{mrn}",
                "Prefer": "return=representation",
            },
        )
        body = self._check(resp)
        if body.get("resourceType") == "Patient":
            return _patient_record(body)
        # On a match HAPI returns 200 with an OperationOutcome instead of the resource;
        # the existing patient's id is in the Location header (Patient/<id>/_history/<v>).
        patient_id = resp.headers["Location"].split("Patient/", 1)[1].split("/", 1)[0]
        return _patient_record(self._check(self._http.get(self._url(f"Patient/{patient_id}"))))

    def get_patient(self, patient_id: str) -> PatientRecord:
        return _patient_record(self._check(self._http.get(self._url(f"Patient/{patient_id}"))))

    def find_patients(self, *, name: str | None = None, mrn: str | None = None) -> list[PatientRecord]:
        params: list[tuple[str, str]] = []
        if name:
            params.append(("name", name))
        if mrn:
            params.append(("identifier", f"{codes.SYNTHETIC_MRN_SYSTEM}|{mrn}"))
        return [_patient_record(r) for r in self._search("Patient", params)]

    # ---- service requests ------------------------------------------------------

    def create_service_request(self, order: OrderRequest) -> ServiceRequestRecord:
        resp = self._http.post(
            self._url("ServiceRequest"),
            json=order.to_fhir(),
            headers={"Prefer": "return=representation"},
        )
        return ServiceRequestRecord.from_fhir(self._check(resp))

    def upsert_service_request(self, order: OrderRequest, match: tuple[str, str]) -> ServiceRequestRecord:
        """Conditional update: replace the one ServiceRequest whose identifier is
        match=(system, value), or create it if there is none. Used for seed fixtures."""
        resp = self._http.put(
            self._url("ServiceRequest"),
            params={"identifier": f"{match[0]}|{match[1]}"},
            json=order.to_fhir(),
            headers={"Prefer": "return=representation"},
        )
        return ServiceRequestRecord.from_fhir(self._check(resp))

    def delete_service_request(self, sr_id: str) -> None:
        self._check(self._http.delete(self._url(f"ServiceRequest/{sr_id}")))

    def get_service_request(self, sr_id: str) -> ServiceRequestRecord:
        return ServiceRequestRecord.from_fhir(self._check(self._http.get(self._url(f"ServiceRequest/{sr_id}"))))

    def search_service_requests(
        self,
        *,
        identifier: tuple[str, str] | None = None,
        patient_id: str | None = None,
        code: Coding | None = None,
        authored_from: datetime | None = None,
        authored_to: datetime | None = None,
    ) -> list[ServiceRequestRecord]:
        """Search ServiceRequests. All given filters are ANDed.

        identifier is (system, value). bodySite has no standard R4 search parameter, so
        callers filter on ServiceRequestRecord.body_sites themselves.
        """
        params: list[tuple[str, str]] = [("_count", "100")]
        if identifier:
            params.append(("identifier", f"{identifier[0]}|{identifier[1]}"))
        if patient_id:
            params.append(("subject", f"Patient/{patient_id}"))
        if code:
            params.append(("code", f"{code.system}|{code.code}"))
        if authored_from:
            params.append(("authored", f"ge{authored_from.isoformat()}"))
        if authored_to:
            params.append(("authored", f"le{authored_to.isoformat()}"))
        return [ServiceRequestRecord.from_fhir(r) for r in self._search("ServiceRequest", params)]

    # ---- communications (patient notifications) -----------------------------------

    def create_communication(self, notification: NotificationRequest) -> CommunicationRecord:
        resp = self._http.post(
            self._url("Communication"),
            json=notification.to_fhir(),
            headers={"Prefer": "return=representation"},
        )
        return CommunicationRecord.from_fhir(self._check(resp))

    def search_communications(
        self, *, patient_id: str | None = None, identifier: tuple[str, str] | None = None
    ) -> list[CommunicationRecord]:
        params = [("_count", "100")]
        if patient_id:
            params.append(("subject", f"Patient/{patient_id}"))
        if identifier:
            params.append(("identifier", f"{identifier[0]}|{identifier[1]}"))
        return [CommunicationRecord.from_fhir(r) for r in self._search("Communication", params)]

    def delete_communication(self, comm_id: str) -> None:
        self._check(self._http.delete(self._url(f"Communication/{comm_id}")))


def _patient_record(resource: dict[str, Any]) -> PatientRecord:
    name = (resource.get("name") or [{}])[0]
    full = " ".join([*name.get("given", []), name.get("family", "")]).strip()
    mrn = next(
        (i["value"] for i in resource.get("identifier", []) if i.get("system") == codes.SYNTHETIC_MRN_SYSTEM),
        None,
    )
    return PatientRecord(id=resource["id"], name=full, mrn=mrn)
