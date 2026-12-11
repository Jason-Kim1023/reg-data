"""Seed jurisdictions, the ontology, and one integration row per checked-in spec."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.connectors.spec_loader import load_specs
from regintel.db import exec_, first, scalar

ONTOLOGY_VERSION = "1.0.0"

CONCEPTS = [
    ("Party", "A person or organization", "canonical.party_v"),
    ("Authorization", "A grant of legal permission", "canonical.authorization_v"),
    ("Filing", "A filing or application submitted to an authority", "canonical.filing_v"),
    ("Proceeding", "A docket or proceeding", "canonical.proceeding_v"),
    ("Asset", "A station, link, or other regulated asset", "canonical.asset_v"),
    ("SpectrumAssignment", "An assigned frequency", "canonical.spectrum_assignment_v"),
    ("Event", "An action, grant, or public notice", "canonical.event_v"),
    ("AuctionBid", "A bid in one round or stage of an auction", "canonical.auction_bid_v"),
]

RELS = [
    ("holds", "Party", "Authorization", "A party holds an authorization"),
    ("contact_for", "Party", "Authorization", "A contact for an authorization"),
    ("authorizes_operation_at", "Authorization", "Asset", "A license authorizes operation at an asset"),
    ("link_endpoint", "Asset", "Asset", "A fixed link terminates at a station"),
    ("assigned_spectrum", "Authorization", "SpectrumAssignment", "Spectrum assigned to an authorization"),
    ("filed_in", "Filing", "Proceeding", "A filing is in a proceeding"),
    ("filed_by", "Party", "Filing", "A party submitted a filing"),
    ("represented_by", "Party", "Party", "A party is represented by another"),
    ("applied_by", "Filing", "Party", "An application was made by a party"),
    ("announces", "Event", "Filing", "A public notice announces a filing"),
    ("concerns", "Filing", "Filing", "A pleading concerns an application"),
    (
        "affiliated_with",
        "Party",
        "Party",
        "Distinct legal entities under common control. entity_merge never rewrites this as same_as",
    ),
    ("child_of", "Asset", "Asset", "A child asset"),
    ("resulted_in", "Event", "Authorization", "An action resulted in an authorization"),
    ("placed", "Party", "AuctionBid", "A party placed a bid"),
    ("bid_in", "AuctionBid", "Event", "A bid was placed in an auction"),
]


@dataclass
class PlatformIds:
    authority_id: UUID
    sources: dict[str, UUID]
    versions: dict[str, UUID]


def put_artifact(
    session: Session,
    *,
    artifact_type: str,
    lineage_key: str,
    payload: dict,
    agent: str = "builder",
    status: str = "approved",
    confidence: float = 1.0,
    basis: dict | None = None,
) -> UUID:
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    existing = first(
        session,
        """
        SELECT artifact_id FROM artifact.artifact
         WHERE lineage_key = :lineage AND artifact_type = :atype AND content_sha256 = :sha
        """,
        lineage=lineage_key,
        atype=artifact_type,
        sha=digest,
    )
    if existing:
        return existing["artifact_id"]
    version = int(
        scalar(
            session,
            """
            SELECT COALESCE(MAX(version), 0) + 1 FROM artifact.artifact
             WHERE lineage_key = :lineage AND artifact_type = :atype
            """,
            lineage=lineage_key,
            atype=artifact_type,
        )
    )
    artifact_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO artifact.artifact (
            artifact_id, artifact_type, schema_version, lineage_key, version,
            produced_by_agent, agent_version, status, confidence, basis_summary,
            payload, content_sha256
        ) VALUES (
            :id, :atype, '1.0.0', :lineage, :version,
            :agent, 'phase4', :status, :confidence, CAST(:basis AS jsonb),
            CAST(:payload AS jsonb), :sha
        )
        """,
        id=artifact_id,
        atype=artifact_type,
        lineage=lineage_key,
        version=version,
        agent=agent,
        status=status,
        confidence=confidence,
        basis=json.dumps(basis if basis is not None else {"documented": 1}),
        payload=raw,
        sha=digest,
    )
    return artifact_id


def seed_platform(session: Session, specs: list[dict[str, Any]] | None = None) -> PlatformIds:
    specs = specs if specs is not None else load_specs()
    exec_(
        session,
        """
        INSERT INTO registry.jurisdiction (jurisdiction_code, name, data_protection_regime)
        VALUES ('US', 'United States', 'sectoral')
        ON CONFLICT (jurisdiction_code) DO NOTHING
        """,
    )
    existing_auth = first(
        session,
        "SELECT authority_id FROM registry.authority WHERE jurisdiction_code = 'US' AND name = :name",
        name="Federal Communications Commission",
    )
    if existing_auth:
        authority_id = existing_auth["authority_id"]
    else:
        authority_id = uuid4()
        exec_(
            session,
            """
            INSERT INTO registry.authority (authority_id, jurisdiction_code, name, short_name, homepage_url)
            VALUES (:id, 'US', 'Federal Communications Commission', 'FCC', 'https://www.fcc.gov')
            """,
            id=authority_id,
        )
    exec_(
        session,
        """
        INSERT INTO ontology.ontology_version (version, change_summary)
        VALUES (:version, 'Phase 4 slice seed')
        ON CONFLICT (version) DO NOTHING
        """,
        version=ONTOLOGY_VERSION,
    )
    for key, definition, table in CONCEPTS:
        exec_(
            session,
            """
            INSERT INTO ontology.concept (concept_key, definition, canonical_table, introduced_in)
            VALUES (:key, :definition, :table, :version)
            ON CONFLICT (concept_key) DO NOTHING
            """,
            key=key,
            definition=definition,
            table=table,
            version=ONTOLOGY_VERSION,
        )
    for rel, src, dst, definition in RELS:
        exec_(
            session,
            """
            INSERT INTO ontology.rel_type (rel_type, from_concept, to_concept, definition, introduced_in)
            VALUES (:rel, :src, :dst, :definition, :version)
            ON CONFLICT (rel_type) DO NOTHING
            """,
            rel=rel,
            src=src,
            dst=dst,
            definition=definition,
            version=ONTOLOGY_VERSION,
        )

    sources: dict[str, UUID] = {}
    versions: dict[str, UUID] = {}
    for spec in _scopes_to_seed(specs):
        _seed_one(session, authority_id, spec, sources, versions)
    return PlatformIds(authority_id=authority_id, sources=sources, versions=versions)


def ensure_scope(session: Session, platform: PlatformIds, spec: dict[str, Any]) -> PlatformIds:
    """Create the integration row for a bound scope that seed has not seen yet."""
    _seed_one(session, platform.authority_id, spec, platform.sources, platform.versions)
    return platform


def _scopes_to_seed(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from regintel.connectors.targets import bind_spec

    chosen: list[dict[str, Any]] = []
    for spec in specs:
        seeds = (spec.get("fixtures") or {}).get("seed_values") or []
        if "{" in spec["scope"]["key"]:
            for values in seeds:
                chosen.append(bind_spec(spec, {str(key): str(value) for key, value in values.items()}))
            continue
        chosen.append(spec)
    return chosen


def _authority_for(session: Session, spec: dict[str, Any], fcc_id: UUID) -> UUID:
    """Use the FCC row for US/FCC specs. Any other authority is created from the spec."""
    source = spec["source"]
    jurisdiction = source["jurisdiction"]
    short = source.get("authority") or ""
    if jurisdiction == "US" and short in {"", "FCC"} and not source.get("authority_name"):
        return fcc_id
    regime = source.get("data_protection_regime") or "unknown"
    if regime not in {"none", "gdpr_like", "sectoral", "strict", "unknown"}:
        raise ValueError(regime)
    exec_(
        session,
        """
        INSERT INTO registry.jurisdiction (jurisdiction_code, name, data_protection_regime)
        VALUES (:code, :name, :regime)
        ON CONFLICT (jurisdiction_code) DO NOTHING
        """,
        code=jurisdiction,
        name=source.get("jurisdiction_name") or jurisdiction,
        regime=regime,
    )
    full = source.get("authority_name") or short
    row = first(
        session,
        """
        SELECT authority_id FROM registry.authority
         WHERE jurisdiction_code = :jur AND name = :name
        """,
        jur=jurisdiction,
        name=full,
    )
    if row:
        return row["authority_id"]
    authority_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO registry.authority (authority_id, jurisdiction_code, name, short_name, homepage_url)
        VALUES (:id, :jur, :name, :short, :home)
        """,
        id=authority_id,
        jur=jurisdiction,
        name=full,
        short=short,
        home=source.get("homepage_url"),
    )
    return authority_id


def _seed_one(
    session: Session,
    authority_id: UUID,
    spec: dict[str, Any],
    sources: dict[str, UUID],
    versions: dict[str, UUID],
) -> None:
    if "{" in spec["scope"]["key"]:
        return
    authority_id = _authority_for(session, spec, authority_id)
    source_key = spec["source"]["key"]
    scope_key = spec["scope"]["key"]
    source_type = spec["source"].get("source_type") or "other"
    name = spec["source"].get("name") or source_key
    row = first(session, "SELECT source_id FROM registry.source WHERE source_key = :key", key=source_key)
    if row:
        source_id = row["source_id"]
    else:
        source_id = uuid4()
        lifecycle = "paused" if spec.get("status") == "parked" else "onboarding"
        exec_(
            session,
            """
            INSERT INTO registry.source (
                source_id, source_key, authority_id, name, source_type, lifecycle_state
            ) VALUES (:id, :key, :auth, :name, :stype, :life)
            """,
            id=source_id,
            key=source_key,
            auth=authority_id,
            name=name,
            stype=source_type,
            life=lifecycle,
        )
    sources[source_key] = source_id
    access = spec["access"]
    exec_(
        session,
        """
        INSERT INTO registry.access_policy (
            source_id, fetch_mode, max_requests_per_min, max_concurrency, min_delay_ms,
            user_agent, respect_robots, robots_stance, incremental_strategy, egress_allowlist,
            denied_methods
        ) VALUES (
            :source, :mode, :rpm, 1, :delay,
            :ua, true, :robots, :incr, :allow, '{POST,PUT,PATCH,DELETE}'
        )
        ON CONFLICT (source_id) DO NOTHING
        """,
        source=source_id,
        mode=spec["fetch"]["mode"],
        rpm=spec["fetch"]["politeness"]["max_requests_per_min"],
        delay=spec["fetch"]["politeness"]["min_delay_ms"],
        ua=spec["fetch"]["politeness"]["user_agent"],
        robots=spec["access"].get("robots") or "unknown",
        incr=spec["update"]["style"]
        if spec["update"]["style"] in {"delta_files", "cursor", "date_window", "snapshot_diff", "none"}
        else "none",
        allow=list(access["egress_allowlist"]),
    )
    lineage = f"{source_key}/{scope_key}"
    spec_art = put_artifact(
        session,
        artifact_type="SourceSpecification",
        lineage_key=lineage,
        payload={"scope": scope_key, "status": spec.get("status")},
        agent="reverse_eng",
    )
    map_art = put_artifact(
        session,
        artifact_type="MappingProposal",
        lineage_key=lineage,
        payload={"ontology_version": ONTOLOGY_VERSION},
        agent="ontology",
    )
    pkg_art = put_artifact(
        session,
        artifact_type="IntegrationPackage",
        lineage_key=lineage,
        payload={"template": spec["fetch"]["template"], "fetch_mode": spec["fetch"]["mode"]},
        agent="builder",
    )
    integ = first(
        session,
        "SELECT integration_id FROM registry.integration WHERE source_id = :source AND scope_key = :scope",
        source=source_id,
        scope=scope_key,
    )
    if integ:
        integration_id = integ["integration_id"]
    else:
        integration_id = uuid4()
        state = "parked" if spec.get("status") == "parked" else "building"
        exec_(
            session,
            """
            INSERT INTO registry.integration (integration_id, source_id, scope_key, state)
            VALUES (:id, :source, :scope, :state)
            """,
            id=integration_id,
            source=source_id,
            scope=scope_key,
            state=state,
        )
    if spec.get("status") == "parked":
        return
    ver = first(
        session,
        """
        SELECT integration_version_id FROM registry.integration_version
         WHERE integration_id = :id AND semver = '1.0.0'
        """,
        id=integration_id,
    )
    if ver:
        versions[scope_key] = ver["integration_version_id"]
        return
    version_id = uuid4()
    config_sha = hashlib.sha256(lineage.encode()).hexdigest()
    exec_(
        session,
        """
        INSERT INTO registry.integration_version (
            integration_version_id, integration_id, semver, template, fetch_mode,
            package_artifact_id, spec_artifact_id, mapping_artifact_id, ontology_version,
            config_sha256, status
        ) VALUES (
            :id, :integration, '1.0.0', :template, :mode,
            :pkg, :spec, :mapping, :ontology, :sha, 'active'
        )
        """,
        id=version_id,
        integration=integration_id,
        template=_template(spec),
        mode=spec["fetch"]["mode"],
        pkg=pkg_art,
        spec=spec_art,
        mapping=map_art,
        ontology=ONTOLOGY_VERSION,
        sha=config_sha,
    )
    exec_(
        session,
        "UPDATE registry.integration SET active_version_id = :ver, state = 'shadow' WHERE integration_id = :id",
        ver=version_id,
        id=integration_id,
    )
    versions[scope_key] = version_id


def _template(spec: dict) -> str:
    template = spec["fetch"]["template"]
    if template in {"bulk_file", "rest_paged", "html_table", "document_harvest", "custom_plugin", "tabular_file"}:
        return template
    raise ValueError(template)
