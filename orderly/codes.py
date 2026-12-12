"""Terminology constants used across Orderly."""

from __future__ import annotations

# Correlation identifier stamped on every order Orderly creates.
ACTION_ID_SYSTEM = "urn:orderly:action-id"

# Identifier system for synthetic patient MRNs created by scripts/seed.py.
SYNTHETIC_MRN_SYSTEM = "urn:orderly:synthetic-mrn"

# Identifier system for orders that were placed "by someone else" (e.g. the look-alike
# order created by the seed script). Deliberately outside the urn:orderly: namespace, so
# nothing about such an order looks like Orderly created it.
LEGACY_ORDER_SYSTEM = "urn:example:legacy-emr:order-id"

CPT_SYSTEM = "http://www.ama-assn.org/go/cpt"
SNOMED_SYSTEM = "http://snomed.info/sct"

# CPT 73721: MRI, any joint of lower extremity, without contrast material.
CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST = "73721"
CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST_DISPLAY = (
    "Magnetic resonance (eg, proton) imaging, any joint of lower extremity; "
    "without contrast material"
)

# SNOMED CT 82169009 |Structure of left knee region (body structure)|.
# A pre-coordinated lateralized concept, so no separate laterality qualifier is needed.
SNOMED_LEFT_KNEE = "82169009"
SNOMED_LEFT_KNEE_DISPLAY = "Structure of left knee region"
