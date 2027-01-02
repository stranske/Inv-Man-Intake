"""Project intake IDs into run-contract/v1 and read historical aliases."""

from __future__ import annotations

from typing import Any

from inv_man_intake.emit.identity_map import IdentityResolver


def entity_identity_refs(
    firm_id: str,
    fund_id: str,
    *,
    resolver: IdentityResolver | None = None,
) -> tuple[str, str]:
    """Return the backplane refs for the resolved intake firm and fund IDs."""
    if resolver is not None:
        return resolver.entity_refs(firm_id, fund_id)
    return IdentityResolver.for_legacy_native_pair(firm_id, fund_id).entity_refs(
        firm_id,
        fund_id,
    )


def normalize_legacy_identity_refs(
    envelope: dict[str, Any],
    *,
    resolver: IdentityResolver | None = None,
) -> dict[str, Any]:
    """Return a canonical view of the original inv-man-ingest alias pair.

    Without ``resolver`` the pair reads as if it were the only registration. Pass
    the registry's resolver to tell apart IDs that collided with an earlier one.
    """
    if (
        envelope.get("schema_version") != "run-contract/v1"
        or envelope.get("repo") != "stranske/Inv-Man-Intake"
        or envelope.get("tool") != "inv-man-ingest"
    ):
        return envelope
    inputs = envelope.get("inputs")
    if not isinstance(inputs, dict):
        return envelope
    firm_id, fund_id = inputs.get("firm_id"), inputs.get("fund_id")
    if not isinstance(firm_id, str) or not isinstance(fund_id, str) or not firm_id or not fund_id:
        return envelope
    # The pair disambiguates a legacy fund prefix from a canonical fund name
    # whose slug itself starts with "fund_".
    if envelope.get("identity_refs") != [f"firm:{firm_id}", f"fund:{fund_id}"]:
        return envelope
    refs = entity_identity_refs(firm_id, fund_id, resolver=resolver)
    return {**envelope, "identity_refs": list(refs)}
