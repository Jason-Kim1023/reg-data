"""Regulatory Intelligence Platform — Phase 2 agent contracts (Pydantic v2).

Design artifact that seeds Phase 4 (`regintel/contracts/`). Every agent reads and writes
exactly these models inside an `Artifact[...]` envelope. Artifacts are immutable once
submitted; a correction is a new version that names its predecessor in `supersedes`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

CONTRACTS_VERSION = "1.0.0"

Confidence = Annotated[float, Field(ge=0.0, le=1.0)]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ---------------------------------------------------------------------------
# Shared building blocks
# ---------------------------------------------------------------------------
class Basis(str, Enum):
    documented = "documented"  # the authority's own docs say so
    observed = "observed"      # seen in captured data or responses
    inferred = "inferred"      # model or heuristic conclusion


class AgentName(str, Enum):
    discovery = "discovery"
    reverse_eng = "reverse_eng"
    ontology = "ontology"
    builder = "builder"
    resolution = "resolution"
    validation = "validation"
    monitoring = "monitoring"
    reasoning = "reasoning"
    orchestrator = "orchestrator"
    human = "human"


class AgentRef(Frozen):
    agent: AgentName
    agent_version: str                       # git sha of prompts + tools
    model: str | None = None                 # e.g. "xai/grok-…"; None for deterministic code
    prompt_hash: str | None = None


class EvidenceRef(Frozen):
    kind: Literal["raw_object", "source_record", "document_span", "url_snapshot", "api_response"]
    object_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    locator: dict[str, Any]                  # {"member":"HD.dat","line":1} | {"page":4,"para":2} | {"css":"tr:nth-child(3)"}
    url: str | None = None
    retrieved_at: datetime


class Claim(Frozen):
    statement: str
    basis: Basis
    confidence: Confidence
    evidence: tuple[EvidenceRef, ...] = ()

    @model_validator(mode="after")
    def evidence_unless_inferred(self) -> "Claim":
        if self.basis is not Basis.inferred and not self.evidence:
            raise ValueError("documented/observed claims must cite evidence")
        return self


class DocRef(Frozen):
    title: str
    url: HttpUrl
    kind: Literal["data_dictionary", "api_docs", "rule", "terms_of_use", "help_page", "notice", "other"]
    retrieved_at: datetime | None = None


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------
class ArtifactStatus(str, Enum):
    draft = "draft"
    submitted = "submitted"
    validated = "validated"
    rejected = "rejected"
    approved = "approved"
    superseded = "superseded"


P = TypeVar("P", bound=BaseModel)


class Artifact(Frozen, Generic[P]):
    """Common envelope for every agent output."""
    artifact_id: UUID = Field(default_factory=uuid4)
    artifact_type: str
    schema_version: str = CONTRACTS_VERSION
    lineage_key: str                         # "fcc.uls/uls.microwave"
    version: int = Field(ge=1)
    supersedes: UUID | None = None
    parent_ids: tuple[UUID, ...] = ()        # artifacts this one was derived from
    produced_by: AgentRef
    workflow_run_id: UUID | None = None
    status: ArtifactStatus = ArtifactStatus.submitted
    confidence: Confidence
    documented_vs_inferred: dict[Basis, int] = Field(default_factory=dict)  # claim counts by basis
    evidence: tuple[EvidenceRef, ...] = ()
    open_questions: tuple[str, ...] = ()
    content_sha256: str | None = None        # set by the artifact store on write
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    payload: P

    @model_validator(mode="after")
    def version_chain(self) -> "Artifact[P]":
        if self.version > 1 and self.supersedes is None:
            raise ValueError("version > 1 must name the artifact it supersedes")
        return self


# ---------------------------------------------------------------------------
# Onboarding entry point
# ---------------------------------------------------------------------------
class OnboardTargetKind(str, Enum):
    jurisdiction = "jurisdiction"            # "US", "DE"
    authority = "authority"                  # "FCC"
    source = "source"                        # "fcc.uls"
    scope = "scope"                          # "fcc.uls/uls.microwave"


class OnboardRequest(Frozen):
    target_kind: OnboardTargetKind
    target_ref: str
    scope_hints: dict[str, Any] = Field(default_factory=dict)   # {"radio_service_group": "microwave"}
    autonomy_profile: Literal["pilot", "mature", "custom"] = "pilot"
    max_sources: int = Field(default=25, ge=1)                   # fan-out cap for jurisdiction/authority targets
    max_repairs_per_source: int = Field(default=3, ge=0, le=10)
    history_mode: Literal["sample", "full_history", "reachable_plus_gap_report", "from_environment"] = "from_environment"
    # from_environment: mock -> sample; production -> full_history for every source
    requested_by: str
    idempotency_key: str


class SourceOutcome(Frozen):
    source_key: str
    scope_key: str | None = None
    final_state: Literal["ACTIVE", "SHADOW", "WAITING_HUMAN", "PARKED", "BLOCKED_NEEDS_HUMAN", "FAILED", "SKIPPED_DUPLICATE"]
    workflow_run_id: UUID
    integration_version: str | None = None
    repairs_used: int = 0
    pending_gates: tuple[str, ...] = ()      # e.g. ("schema_review:ext_fcc_els_experiment",)
    reason: str | None = None


class OnboardResult(Frozen):
    request_id: UUID
    target_kind: OnboardTargetKind
    target_ref: str
    discovered_sources: tuple[str, ...]
    outcomes: tuple[SourceOutcome, ...]
    status: Literal["completed", "partially_completed", "waiting_human", "failed"]
    summary: str


# ---------------------------------------------------------------------------
# Agent 1: Source discovery
# ---------------------------------------------------------------------------
class AccessKind(str, Enum):
    bulk_file = "bulk_file"
    rest_api = "rest_api"
    html_search = "html_search"
    browser_portal = "browser_portal"
    rss = "rss"
    document_repo = "document_repo"


class AccessMethod(Frozen):
    kind: AccessKind
    base_url: HttpUrl
    is_official_feed: bool
    auth: Literal["none", "api_key", "account", "unknown"] = "none"
    formats: tuple[str, ...] = ()
    notes: str | None = None


class ObservedBarrier(Frozen):
    """Phase 3: one access observation per host and egress. Recorded, never evaded."""
    host: str
    status: int | str
    egress: Literal["box", "webfetch", "vm", "other"]
    observed_at: datetime
    note: str | None = None


class SourceDiscoverySpec(Frozen):
    source_key: str = Field(pattern=r"^[a-z0-9]+(\.[a-z0-9_]+)+$")
    name: str
    authority: str
    sub_authority: str | None = None
    jurisdiction: str                        # ISO 3166 code
    source_type: Literal["licensing_db", "filing_system", "docket_system", "registry", "gazette", "other"]
    access_methods: tuple[AccessMethod, ...]
    documentation: tuple[DocRef, ...] = ()
    formats: tuple[str, ...] = ()
    auth: Literal["none", "api_key", "account", "unknown"] = "unknown"
    update_cadence: str | None = None
    terms_of_use: DocRef | None = None
    access_barrier: Literal["none", "captcha", "login_required", "explicit_access_control", "tos_prohibits", "http_block"] = "none"
    robots: Literal["allow", "partial", "disallow_all", "unreachable", "unknown"] = "unknown"
    observed_barriers: tuple[ObservedBarrier, ...] = ()
    known_limitations: tuple[Claim, ...] = ()
    related_sources: tuple[str, ...] = ()
    candidate_scopes: tuple[str, ...] = ()   # "uls.microwave", "ecfs.docket.17-108", "icfs.sat"
    discovery_confidence: Confidence


# ---------------------------------------------------------------------------
# Agent 2: Source specification (full declarative spec lives in source_spec.schema.yaml;
# this is the typed in-memory form the agents exchange)
# ---------------------------------------------------------------------------
class FieldType(str, Enum):
    string = "string"
    integer = "integer"
    decimal = "decimal"
    boolean = "boolean"
    date = "date"
    datetime = "datetime"
    enum = "enum"
    json = "json"
    text = "text"


class SourceField(Frozen):
    name: str
    position: int | None = None              # bulk positional (1-indexed)
    json_path: str | None = None             # REST
    selector: str | None = None              # HTML/browser CSS or XPath
    type: FieldType
    format: str | None = None                # "MM/DD/YYYY"
    nullable: bool = True
    enum: str | None = None
    pii: bool = False
    description: Claim | None = None

    @model_validator(mode="after")
    def one_locator(self) -> "SourceField":
        if sum(x is not None for x in (self.position, self.json_path, self.selector)) != 1:
            raise ValueError("exactly one of position/json_path/selector")
        return self


class IdentifierDef(Frozen):
    field: str
    scheme: str                              # "fcc.uls_usi", "fcc.frn"
    scope: Literal["record", "source", "authority", "global"] = "source"
    pattern: str | None = None


class SourceRecordType(Frozen):
    name: str
    grain: str
    identifiers: tuple[IdentifierDef, ...]
    fields: tuple[SourceField, ...]


class SourceJoin(Frozen):
    from_record: str
    to_record: str
    on: tuple[tuple[str, str], ...]
    cardinality: Literal["one_to_one", "one_to_many", "many_to_one", "many_to_many"]
    basis: Basis


class EnumValue(Frozen):
    code: str
    label: str
    canonical: str | None = None
    basis: Basis


class LifecycleState(Frozen):
    name: str
    source_codes: tuple[str, ...] = ()
    terminal: bool = False


class Lifecycle(Frozen):
    record: str
    states: tuple[LifecycleState, ...]
    transitions: tuple[tuple[str, str], ...] = ()
    basis: Basis


class Pagination(Frozen):
    style: Literal["none", "offset_limit", "page_number", "cursor", "date_window", "next_link", "click_next"]
    page_size: int | None = None
    params: dict[str, str] = Field(default_factory=dict)


class Politeness(Frozen):
    max_requests_per_min: int = 30
    max_concurrency: int = 2
    min_delay_ms: int = 1000
    cache_ttl_seconds: int = 86400
    respect_robots: bool = True
    user_agent: str = "RegIntelBot/0.1 (+contact)"


class UpdateMechanism(Frozen):
    style: Literal["full_snapshot", "delta_files", "cursor", "date_window", "snapshot_diff"]
    upsert_key: tuple[str, ...] = ()
    delete_signal: str | None = None
    cadence: str | None = None


class SourceSpecification(Frozen):
    source_key: str
    scope_key: str
    spec_format_version: str = "1.0"
    access: AccessMethod
    fetch_mode: Literal["http", "browser"]
    pagination: Pagination = Pagination(style="none")
    update: UpdateMechanism
    politeness: Politeness = Politeness()
    records: tuple[SourceRecordType, ...]
    joins: tuple[SourceJoin, ...] = ()
    enumerations: dict[str, tuple[EnumValue, ...]] = Field(default_factory=dict)
    lifecycles: tuple[Lifecycle, ...] = ()
    page_signature: dict[str, Any] | None = None   # selectors + DOM shape hash for drift detection
    provenance_requirements: tuple[str, ...] = ()
    samples: tuple[EvidenceRef, ...] = ()
    uncertainties: tuple[Claim, ...] = ()


# ---------------------------------------------------------------------------
# Agent 3: Mapping and schema change
# ---------------------------------------------------------------------------
class FieldRule(Frozen):
    target: str                              # canonical attribute or "ext.<column>"
    expr: str                                # mapping-DSL: parse_date(grant_date, "MM/DD/YYYY")


class EntityMap(Frozen):
    source_record: str
    concept: str                             # "Authorization"
    subtype: str | None = None
    extension: str | None = None             # "ext_fcc_uls_license"
    when: str | None = None                  # DSL predicate
    rules: tuple[FieldRule, ...]
    identifiers: tuple[IdentifierDef, ...] = ()
    confidence: Confidence


class RelationshipMap(Frozen):
    rel_type: str                            # "holds"
    from_record: str
    to_record: str
    via: tuple[tuple[str, str], ...]
    when: str | None = None
    valid_from_expr: str | None = None
    confidence: Confidence


class UnmappedField(Frozen):
    record: str
    field: str
    disposition: Literal["source_attribute", "ignored_with_reason", "needs_extension"]
    reason: str


class MappingProposal(Frozen):
    source_key: str
    scope_key: str
    spec_artifact_id: UUID
    ontology_version: str
    entity_maps: tuple[EntityMap, ...]
    relationship_maps: tuple[RelationshipMap, ...] = ()
    unmapped: tuple[UnmappedField, ...] = ()
    required_changes: tuple[UUID, ...] = ()  # SchemaChangeProposal artifact ids
    rationale: tuple[Claim, ...] = ()


class ChangeSize(str, Enum):
    none = "none"      # ladder 0
    small = "small"    # ladder 1: new source attribute -> automatic
    medium = "medium"  # ladder 2: extension table -> quick sign-off in pilot
    large = "large"    # ladder 3-5: new/modified shared concept or relationship -> human approval


LADDER_TO_SIZE = {0: ChangeSize.none, 1: ChangeSize.small, 2: ChangeSize.medium,
                  3: ChangeSize.large, 4: ChangeSize.large, 5: ChangeSize.large}


class SchemaChangeProposal(Frozen):
    ladder_level: int = Field(ge=0, le=5)
    change_size: ChangeSize
    target: Literal["none", "source_attribute", "extension_table", "canonical_relationship",
                    "canonical_entity", "concept_modification"]
    name: str
    motivation: tuple[Claim, ...]
    affected_sources: tuple[str, ...]
    ddl_preview: str
    alembic_revision: str | None = None
    backward_compatible: bool
    rollback_plan: str
    alternatives_considered: tuple[str, ...]

    @model_validator(mode="after")
    def size_matches_ladder(self) -> "SchemaChangeProposal":
        if LADDER_TO_SIZE[self.ladder_level] is not self.change_size:
            raise ValueError("change_size must match ladder_level")
        if self.change_size in (ChangeSize.medium, ChangeSize.large) and not self.alternatives_considered:
            raise ValueError("medium/large proposals must list alternatives considered")
        return self


# ---------------------------------------------------------------------------
# Agent 4: Integration package
# ---------------------------------------------------------------------------
class TestCase(Frozen):
    name: str
    fixture: EvidenceRef
    expect: dict[str, Any]                   # expected extracted fields / canonical rows / counts


class RuleDef(Frozen):
    name: str
    kind: Literal["type", "not_null", "unique_key", "fk", "enum_domain", "row_count_reconcile", "range", "regex", "custom_sql"]
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    blocking: bool = True


class PluginCode(Frozen):
    language: Literal["python"] = "python"
    entrypoint: str
    code_sha256: str
    reason_template_insufficient: str


class IntegrationPackage(Frozen):
    source_key: str
    scope_key: str
    integration_version: str                 # semver
    template: Literal["bulk_file", "rest_paged", "html_table", "document_harvest", "custom_plugin"]
    fetch_mode: Literal["http", "browser"]
    connector_config: dict[str, Any]         # validated against the template's config schema
    spec_artifact_id: UUID
    mapping_artifact_id: UUID
    ontology_version: str
    plugin: PluginCode | None = None
    tests: tuple[TestCase, ...]
    validation_rules: tuple[RuleDef, ...]
    schedule_cron: str | None = None
    egress_allowlist: tuple[str, ...]
    politeness: Politeness

    @model_validator(mode="after")
    def plugin_only_for_custom(self) -> "IntegrationPackage":
        if (self.template == "custom_plugin") != (self.plugin is not None):
            raise ValueError("plugin must be set iff template == custom_plugin")
        return self


# ---------------------------------------------------------------------------
# Agent 6: Validation
# ---------------------------------------------------------------------------
class CheckResult(Frozen):
    name: str
    kind: str
    passed: bool
    expected: Any = None
    observed: Any = None
    evidence: tuple[EvidenceRef, ...] = ()


class ValidationReport(Frozen):
    subject_artifact_id: UUID
    subject_type: str
    verdict: Literal["pass", "pass_with_warnings", "fail"]
    checks: tuple[CheckResult, ...]
    metrics: dict[str, float] = Field(default_factory=dict)  # reconciliation, null rates, round-trip %
    blocking_issues: tuple[str, ...] = ()
    returned_to: Literal["reverse_eng", "ontology", "builder", "resolution", "document_extract"] | None = None
    repair_hint: str | None = None

    @model_validator(mode="after")
    def fail_needs_route(self) -> "ValidationReport":
        if self.verdict == "fail" and self.returned_to is None:
            raise ValueError("a failing report must say which agent repairs it")
        return self


# ---------------------------------------------------------------------------
# Agent 5: Entity resolution
# ---------------------------------------------------------------------------
class EntityMatchProposal(Frozen):
    concept: str = "Party"
    candidates: tuple[UUID, UUID]            # canonical entity ids, never source rows
    decision: Literal["same_as", "not_same_as", "related", "unresolved"]
    features: dict[str, float]               # frn_exact, name_sim, address_sim, shared_ids
    score: Confidence
    rule: Literal["exact_identifier", "scored", "llm_adjudicated", "human"]
    evidence: tuple[EvidenceRef, ...]
    reversible: Literal[True] = True


# ---------------------------------------------------------------------------
# Agent 7: Monitoring
# ---------------------------------------------------------------------------
class ChangeKind(str, Enum):
    field_added = "field_added"
    field_removed = "field_removed"
    type_changed = "type_changed"
    enum_new_value = "enum_new_value"
    volume_anomaly = "volume_anomaly"
    endpoint_moved = "endpoint_moved"
    doc_changed = "doc_changed"
    selector_drift = "selector_drift"
    page_structure_changed = "page_structure_changed"
    access_blocked = "access_blocked"
    ingest_failed = "ingest_failed"
    extractor_upgrade = "extractor_upgrade"


class ChangeDetectionEvent(Frozen):
    source_key: str
    scope_key: str
    integration_version: str
    detected_at: datetime
    kind: ChangeKind
    severity: Literal["info", "warn", "breaking"]
    diff: dict[str, Any]
    evidence: tuple[EvidenceRef, ...]
    reentry_state: Literal["INVESTIGATING", "SPEC_REPAIR", "MAPPING_PROPOSED", "INTEGRATION_BUILD",
                           "DOCUMENT_EXTRACT", "BACKFILLING", "BLOCKED_NEEDS_HUMAN", "NONE"]
    suggested_action: str


# ---------------------------------------------------------------------------
# Document extraction (workflow step document_extract)
# ---------------------------------------------------------------------------
class BBox(Frozen):
    page: int = Field(ge=1)
    x0: float
    y0: float
    x1: float
    y1: float                                # PDF user-space points


class PageExtract(Frozen):
    page: int = Field(ge=1)
    method: Literal["native", "ocr", "vision", "skipped"]
    quality: Confidence
    char_count: int = 0
    ocr_confidence: Confidence | None = None
    issues: tuple[str, ...] = ()             # empty, garbled, low_confidence, cid_font


class TextChunkRef(Frozen):
    ordinal: int
    page_start: int
    page_end: int
    heading_path: tuple[str, ...] = ()
    char_start: int
    char_end: int
    locators: tuple[BBox, ...]               # every chunk is traceable to a page/bbox in the original
    markdown_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DocumentExtractionResult(Frozen):
    """Artifact for the document_extract step. Full markdown lives in doc.document_text, not here."""
    document_version_id: UUID
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    extractor: str                           # docling, pymupdf, pdfplumber, ocrmypdf, grok_vision, hybrid
    extractor_version: str
    method: Literal["native", "ocr", "vision", "hybrid"]
    role: Literal["candidate", "active", "retired"] = "candidate"
    markdown_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality_score: Confidence
    language: str | None = None
    page_count: int
    char_count: int
    reused_from_text_id: UUID | None = None  # same bytes already extracted
    pages: tuple[PageExtract, ...]
    chunks: tuple[TextChunkRef, ...]
    document_text_id: UUID | None = None     # filled once the row is written


# ---------------------------------------------------------------------------
# Agent runtime. Production is the Grok CLI subprocess in regintel.agents.runtime.
# The argv contract and the flags that are assumptions are documented there.
# ---------------------------------------------------------------------------
class AgentRunRequest(Frozen):
    agent: AgentName
    agent_version: str
    expected_artifact_type: str              # must be a key of ARTIFACT_TYPES
    input_artifact_ids: tuple[UUID, ...]
    prompt_ref: str | None = None            # repo path or content hash; how the CLI takes a prompt is to-confirm
    working_dir: str                         # sandbox directory for this step
    timeout_seconds: int = Field(default=600, ge=1)
    runtime: Literal["xai_api", "grok_cli", "fixture"]


class AgentRunResult(Frozen):
    request_fingerprint: str
    runtime: Literal["xai_api", "grok_cli", "fixture"]
    ok: bool
    artifact_id: UUID | None = None
    exit_code: int | None = None             # process status when runtime is grok_cli; meaning to-confirm
    logs_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    tokens_in: int | None = None
    tokens_out: int | None = None
    duration_ms: int
    error: str | None = None

class CoverageGap(Frozen):
    """One thing the backfill could not legally or technically reach."""
    what: str
    why: str
    host: str | None = None
    http_status: int | None = None
    observed_at: datetime | None = None
    evidence: str | None = None


class CoverageReport(Frozen):
    """Coverage report. Required at the end of every production onboard, with attachment counts and gap reasons."""
    source_key: str
    scope_key: str
    history_mode: Literal["sample", "full_history", "reachable_plus_gap_report"]
    generated_at: datetime
    reachable_summary: dict[str, Any] = Field(default_factory=dict)
    gaps: tuple[CoverageGap, ...] = ()


ARTIFACT_TYPES: dict[str, type[BaseModel]] = {
    m.__name__: m for m in (
        OnboardRequest, OnboardResult, SourceDiscoverySpec, SourceSpecification, MappingProposal,
        SchemaChangeProposal, IntegrationPackage, ValidationReport, EntityMatchProposal,
        ChangeDetectionEvent, DocumentExtractionResult, AgentRunRequest, AgentRunResult,
        CoverageReport,
    )
}


# ---------------------------------------------------------------------------
# Autonomy policy (loaded from autonomy_policy.yaml)
# ---------------------------------------------------------------------------
GateMode = Literal["block", "human", "human_quick", "auto_if_validator_pass", "auto", "auto_if_score_ge_0_97"]


class HardRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    when: str
    decision: Literal["block", "human"]


class GateConfig(BaseModel):
    model_config = ConfigDict(extra="allow")   # size/severity/rule keys: small, medium, breaking, exact_identifier…
    default: GateMode | None = None
    overrides: dict[str, GateMode] = Field(default_factory=dict)

    @model_validator(mode="after")
    def extra_values_are_modes(self) -> "GateConfig":
        allowed = set(GateMode.__args__)
        for k, v in (self.model_extra or {}).items():
            if v not in allowed:
                raise ValueError(f"{k}: {v!r} is not a gate mode")
        return self


class Profile(BaseModel):
    gates: dict[str, GateConfig]
    human_quick_sla_hours: int


class RobotsOverrideEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_key: str
    scope_key: str | None = None
    approver: str
    approved_at: str
    reason: str
    max_requests_per_min: int
    max_concurrency: int = 1
    min_delay_ms: int
    allowed: str
    denied: str


class RobotsOverridePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requires: list[str]
    also_requires: list[str] = []
    approved: list[RobotsOverrideEntry] = []


class RobotsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default: Literal["respect"] = "respect"
    override: RobotsOverridePolicy


class AutonomyPolicy(BaseModel):
    policy_version: str
    active_profile: Literal["pilot", "mature", "custom"]
    hard_rules: list[HardRule]
    repair: dict[str, Any]
    profiles: dict[str, Profile]
    robots: RobotsPolicy
    history: dict[str, Any]                  # mock: sample; production: full_history
    pace: dict[str, Any]
    access_ladder: dict[str, Any]
    operations: dict[str, Any]
    definition_of_done: dict[str, Any]
    worker: dict[str, Any]
    promotion: dict[str, Any]
    demotion: dict[str, Any]

    @model_validator(mode="after")
    def profiles_cover_same_gates(self) -> "AutonomyPolicy":
        names = {k: set(p.gates) for k, p in self.profiles.items()}
        first = next(iter(names.values()))
        if any(v != first for v in names.values()):
            raise ValueError("every profile must configure the same gates")
        return self
