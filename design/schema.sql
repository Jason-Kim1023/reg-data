-- Regulatory Intelligence Platform — Phase 2 initial database architecture
-- Target: PostgreSQL 17+ with pgvector, btree_gist, pg_trgm.
-- Design only: this seeds Phase 4. Every canonical/graph fact is bitemporal:
--   valid_from / valid_to       = when it was legally/actually true (NULL valid_to = open)
--   recorded_at / superseded_at = when the platform believed it (NULL superseded_at = current belief)
-- Rows are never updated in place except to set superseded_at; a correction inserts a new version.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SCHEMA IF NOT EXISTS registry;
CREATE SCHEMA IF NOT EXISTS ontology;
CREATE SCHEMA IF NOT EXISTS artifact;
CREATE SCHEMA IF NOT EXISTS workflow;
CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS extracted;
CREATE SCHEMA IF NOT EXISTS canonical;
CREATE SCHEMA IF NOT EXISTS graph;
CREATE SCHEMA IF NOT EXISTS evidence;
CREATE SCHEMA IF NOT EXISTS doc;
CREATE SCHEMA IF NOT EXISTS resolution;
CREATE SCHEMA IF NOT EXISTS quality;
CREATE SCHEMA IF NOT EXISTS search;
CREATE SCHEMA IF NOT EXISTS audit;

-- ===================================================================
-- REGISTRY: jurisdictions, authorities, sources, integrations
-- ===================================================================
CREATE TABLE registry.jurisdiction (
  jurisdiction_code     text PRIMARY KEY,               -- ISO 3166-1/2: 'US', 'DE', 'BR-SP'
  name                  text NOT NULL,
  parent_code           text REFERENCES registry.jurisdiction,
  languages             text[] NOT NULL DEFAULT '{}',   -- BCP-47
  data_protection_regime text NOT NULL DEFAULT 'none'
      CHECK (data_protection_regime IN ('none','gdpr_like','sectoral','strict','unknown')),
  pii_policy            jsonb NOT NULL DEFAULT '{"store_public_pii": true}',  -- tightened per jurisdiction later
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE registry.authority (
  authority_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  jurisdiction_code     text NOT NULL REFERENCES registry.jurisdiction,
  parent_authority_id   uuid REFERENCES registry.authority,  -- FCC -> WTB, OET, Space Bureau, OIA
  name                  text NOT NULL,
  short_name            text,
  homepage_url          text,
  UNIQUE (jurisdiction_code, name)
);

CREATE TABLE registry.source (
  source_id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_key            text NOT NULL UNIQUE,            -- 'fcc.uls', 'fcc.ecfs'
  authority_id          uuid NOT NULL REFERENCES registry.authority,
  name                  text NOT NULL,
  source_type           text NOT NULL CHECK (source_type IN
      ('licensing_db','filing_system','docket_system','registry','gazette','other')),
  lifecycle_state       text NOT NULL DEFAULT 'proposed' CHECK (lifecycle_state IN
      ('proposed','investigating','onboarding','active','paused','blocked_needs_human','retired')),
  current_discovery_artifact_id uuid,                    -- -> artifact.artifact (SourceDiscoverySpec)
  current_spec_artifact_id      uuid,                    -- -> artifact.artifact (SourceSpecification)
  discovery_confidence  numeric(4,3),
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE registry.access_method (
  access_method_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id             uuid NOT NULL REFERENCES registry.source ON DELETE CASCADE,
  kind                  text NOT NULL CHECK (kind IN ('bulk_file','rest_api','html_search','browser_portal','rss','document_repo')),
  is_official_feed      boolean NOT NULL,                -- official API/bulk preferred over scraping
  base_url              text NOT NULL,
  auth                  text NOT NULL DEFAULT 'none' CHECK (auth IN ('none','api_key','account','unknown')),
  formats               text[] NOT NULL DEFAULT '{}',
  priority              int NOT NULL DEFAULT 100,        -- lower = preferred
  UNIQUE (source_id, kind, base_url)
);

CREATE TABLE registry.access_policy (
  source_id             uuid PRIMARY KEY REFERENCES registry.source ON DELETE CASCADE,
  fetch_mode            text NOT NULL CHECK (fetch_mode IN ('http','browser')),
  max_requests_per_min  int NOT NULL DEFAULT 30,
  max_concurrency       int NOT NULL DEFAULT 2,
  min_delay_ms          int NOT NULL DEFAULT 1000,
  user_agent            text NOT NULL,
  respect_robots        boolean NOT NULL DEFAULT true,   -- default policy: respect robots.txt
  robots_stance         text NOT NULL DEFAULT 'unknown' CHECK (robots_stance IN ('allow','partial','disallow_all','unreachable','unknown')),
  cache_ttl_seconds     int NOT NULL DEFAULT 86400,
  incremental_strategy  text NOT NULL CHECK (incremental_strategy IN ('delta_files','cursor','date_window','snapshot_diff','none')),
  egress_allowlist      text[] NOT NULL,                 -- hosts the connector may reach
  denied_methods        text[] NOT NULL DEFAULT '{POST,PUT,PATCH,DELETE}', -- e.g. block ECFS filing submission
  blocked_reason        text CHECK (blocked_reason IN ('captcha','login_required','explicit_access_control','tos_prohibits','http_block','robots_disallow')),
  blocked_since         timestamptz,                     -- flagged for human handling; never auto-defeated
  updated_at            timestamptz NOT NULL DEFAULT now()
);

-- Phase 3: append-only log of what each host returned from each egress (box, vm, ...). Drives the egress_blocked hard rule.
CREATE TABLE registry.access_observation (
  access_observation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source_id             uuid NOT NULL REFERENCES registry.source ON DELETE CASCADE,
  host                  text NOT NULL,
  url                   text,
  egress                text NOT NULL CHECK (egress IN ('box','webfetch','vm','browser','other')),
  http_status           int,
  outcome               text NOT NULL CHECK (outcome IN ('ok','http_block','login_required','captcha','robots_disallow','rate_limited','error')),
  observed_at           timestamptz NOT NULL DEFAULT now(),
  note                  text
);
CREATE INDEX access_observation_source_host_idx ON registry.access_observation (source_id, host, observed_at DESC);

-- Explicit human approval to fetch despite a restrictive robots.txt. Absence = respect (do not fetch).
-- One live override per source. Rate limits here cap the connector (must be <= the values in autonomy_policy).
CREATE TABLE registry.robots_override (
  source_id             uuid PRIMARY KEY REFERENCES registry.source ON DELETE CASCADE,
  scope_key             text,
  approver              text NOT NULL,
  approved_at           date NOT NULL,
  reason                text NOT NULL,
  max_requests_per_min  int NOT NULL CHECK (max_requests_per_min >= 1),
  max_concurrency       int NOT NULL DEFAULT 1 CHECK (max_concurrency >= 1),
  min_delay_ms          int NOT NULL CHECK (min_delay_ms >= 0),
  scope                 text NOT NULL DEFAULT 'ui_equivalent_only' CHECK (scope IN ('ui_equivalent_only')),
  recorded_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE registry.integration (
  integration_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id             uuid NOT NULL REFERENCES registry.source,
  scope_key             text NOT NULL,                   -- 'uls.microwave', 'ecfs.docket.17-108', 'icfs.sat'
  active_version_id     uuid,                            -- -> registry.integration_version
  state                 text NOT NULL DEFAULT 'building' CHECK (state IN ('building','shadow','active','paused','parked','retired')),  -- parked: ELS mock exclusion
  UNIQUE (source_id, scope_key)
);

CREATE TABLE registry.integration_version (
  integration_version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  integration_id        uuid NOT NULL REFERENCES registry.integration,
  semver                text NOT NULL,
  template              text NOT NULL CHECK (template IN ('bulk_file','rest_paged','html_table','document_harvest','custom_plugin')),
  fetch_mode            text NOT NULL CHECK (fetch_mode IN ('http','browser')),
  package_artifact_id   uuid NOT NULL,                   -- IntegrationPackage
  spec_artifact_id      uuid NOT NULL,                   -- pinned SourceSpecification
  mapping_artifact_id   uuid NOT NULL,                   -- pinned MappingProposal
  ontology_version      text NOT NULL,
  config_sha256         text NOT NULL,
  plugin_sha256         text,                            -- escape hatch only
  schedule_cron         text,
  status                text NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate','validated','shadow','active','superseded','rolled_back','rejected')),
  activated_at          timestamptz,
  deactivated_at        timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (integration_id, semver)
);
CREATE UNIQUE INDEX integration_one_active ON registry.integration_version (integration_id) WHERE status = 'active';

-- ===================================================================
-- ONTOLOGY: concepts, relationship types, extensions, versions, proposals
-- ===================================================================
CREATE TABLE ontology.ontology_version (
  version               text PRIMARY KEY,                -- semver '0.3.0'
  released_at           timestamptz NOT NULL DEFAULT now(),
  change_summary        text NOT NULL,
  approved_by           text                              -- reviewer for medium/large changes
);

CREATE TABLE ontology.concept (
  concept_key           text PRIMARY KEY,                -- 'Authorization', 'Authorization.License'
  parent_key            text REFERENCES ontology.concept,
  definition            text NOT NULL,
  canonical_table       text NOT NULL,                   -- 'canonical.authorization_v'
  introduced_in         text NOT NULL REFERENCES ontology.ontology_version,
  deprecated_in         text REFERENCES ontology.ontology_version,
  not_to_confuse_with   text[] NOT NULL DEFAULT '{}'
);

CREATE TABLE ontology.concept_attribute (
  concept_key           text NOT NULL REFERENCES ontology.concept,
  attribute             text NOT NULL,
  data_type             text NOT NULL,
  required              boolean NOT NULL DEFAULT false,
  definition            text NOT NULL,
  introduced_in         text NOT NULL REFERENCES ontology.ontology_version,
  PRIMARY KEY (concept_key, attribute)
);

CREATE TABLE ontology.rel_type (
  rel_type              text PRIMARY KEY,                -- holds, concerns, filed_in, resulted_in, affiliated_with, ...
  from_concept          text NOT NULL REFERENCES ontology.concept,
  to_concept            text NOT NULL REFERENCES ontology.concept,
  definition            text NOT NULL,
  temporal              boolean NOT NULL DEFAULT true,
  cardinality           text NOT NULL DEFAULT 'many_to_many',
  introduced_in         text NOT NULL REFERENCES ontology.ontology_version
);
-- Core relationship types (seeded with the ontology, not here): holds, contact_for, filed_in, filed_by,
-- represented_by, authorizes_operation_at, link_endpoint, assigned_spectrum, concerns, resulted_in,
-- announces, child_of, and affiliated_with (Party→Party: distinct legal entities under common control
-- or a parent/subsidiary. entity_merge never collapses these into same_as).

CREATE TABLE ontology.extension (
  extension_key         text PRIMARY KEY,                -- 'ext_fcc_uls_license'
  concept_key           text NOT NULL REFERENCES ontology.concept,
  scope                 text NOT NULL CHECK (scope IN ('jurisdiction','source')),
  scope_ref             text NOT NULL,                   -- 'US' or 'fcc.uls'
  physical_table        text NOT NULL,
  introduced_in         text NOT NULL REFERENCES ontology.ontology_version
);

CREATE TABLE ontology.schema_proposal (
  proposal_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  artifact_id           uuid NOT NULL,                   -- SchemaChangeProposal artifact
  ladder_level          smallint NOT NULL CHECK (ladder_level BETWEEN 0 AND 5),
  change_size           text NOT NULL CHECK (change_size IN ('none','small','medium','large')),
  target                text NOT NULL,
  status                text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','auto_applied','awaiting_review','approved','rejected','applied','rolled_back')),
  alembic_revision      text,
  target_ontology_version text REFERENCES ontology.ontology_version,
  decided_by            text,
  decided_at            timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ontology.adr (
  adr_id                serial PRIMARY KEY,
  title                 text NOT NULL,
  proposal_id           uuid REFERENCES ontology.schema_proposal,
  body_md               text NOT NULL,
  status                text NOT NULL DEFAULT 'accepted',
  created_at            timestamptz NOT NULL DEFAULT now()
);

-- ===================================================================
-- ARTIFACTS: immutable agent outputs (contracts) + lineage
-- ===================================================================
CREATE TABLE artifact.artifact (
  artifact_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  artifact_type         text NOT NULL,                   -- 'SourceSpecification', ...
  schema_version        text NOT NULL,                   -- contract semver
  lineage_key           text NOT NULL,                   -- 'fcc.uls/uls.microwave'
  version               int NOT NULL,
  supersedes            uuid REFERENCES artifact.artifact,
  produced_by_agent     text NOT NULL,
  agent_version         text NOT NULL,
  model                 text,
  prompt_hash           text,
  workflow_run_id       uuid,
  status                text NOT NULL CHECK (status IN ('draft','submitted','validated','rejected','approved','superseded')),
  confidence            numeric(4,3) NOT NULL,
  basis_summary         jsonb NOT NULL DEFAULT '{}',     -- counts of documented/observed/inferred claims
  payload               jsonb NOT NULL,
  blob_sha256           text,                            -- large payload parts in object storage
  content_sha256        text NOT NULL,
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (lineage_key, artifact_type, version)
);
CREATE INDEX artifact_run_idx ON artifact.artifact (workflow_run_id);
CREATE INDEX artifact_type_status_idx ON artifact.artifact (artifact_type, status);

CREATE TABLE artifact.artifact_edge (            -- lineage: output derived from input
  parent_artifact_id    uuid NOT NULL REFERENCES artifact.artifact,
  child_artifact_id     uuid NOT NULL REFERENCES artifact.artifact,
  relation              text NOT NULL DEFAULT 'derived_from',
  PRIMARY KEY (parent_artifact_id, child_artifact_id, relation)
);

-- ===================================================================
-- WORKFLOW: Postgres-native durable orchestration
-- ===================================================================
CREATE TABLE workflow.onboard_request (
  request_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  target_kind           text NOT NULL CHECK (target_kind IN ('jurisdiction','authority','source','scope')),
  target_ref            text NOT NULL,                   -- 'US', 'FCC', 'fcc.uls', 'fcc.uls/uls.microwave'
  scope_hints           jsonb NOT NULL DEFAULT '{}',     -- {"radio_service_group":"microwave"}
  autonomy_profile      text NOT NULL DEFAULT 'pilot',
  requested_by          text NOT NULL,
  history_mode          text NOT NULL DEFAULT 'from_environment'
                          CHECK (history_mode IN ('sample','full_history','reachable_plus_gap_report','from_environment')),
  idempotency_key       text NOT NULL UNIQUE,
  status                text NOT NULL DEFAULT 'accepted' CHECK (status IN ('accepted','fanning_out','running','completed','partially_completed','failed','cancelled')),
  result_artifact_id    uuid,                            -- OnboardResult
  created_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz
);

CREATE TABLE workflow.workflow_run (
  run_id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workflow_type         text NOT NULL CHECK (workflow_type IN ('onboard_target','discover','onboard_source','ingest','schema_change','resolve_entities','drift_repair','document_extract','backfill')),
  workflow_version      text NOT NULL,                   -- code version of the workflow definition
  parent_run_id         uuid REFERENCES workflow.workflow_run, -- fan-out tree
  request_id            uuid REFERENCES workflow.onboard_request,
  source_id             uuid REFERENCES registry.source,
  scope_key             text,
  state                 text NOT NULL,                   -- onboarding state machine state (see design)
  status                text NOT NULL DEFAULT 'running' CHECK (status IN ('running','waiting','completed','failed','parked','cancelled')),
  input                 jsonb NOT NULL DEFAULT '{}',
  context               jsonb NOT NULL DEFAULT '{}',     -- current artifact ids, repair counters
  repair_count          int NOT NULL DEFAULT 0,
  max_repairs           int NOT NULL DEFAULT 3,
  idempotency_key       text NOT NULL UNIQUE,
  reentered_from_event  uuid,                            -- ChangeDetectionEvent artifact id
  started_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz
);
CREATE INDEX workflow_run_state_idx ON workflow.workflow_run (status, state);
CREATE INDEX workflow_run_parent_idx ON workflow.workflow_run (parent_run_id);
CREATE UNIQUE INDEX one_live_onboarding_per_scope ON workflow.workflow_run (source_id, scope_key)
  WHERE workflow_type IN ('onboard_source','drift_repair') AND status IN ('running','waiting');

CREATE TABLE workflow.workflow_step (
  step_id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id                uuid NOT NULL REFERENCES workflow.workflow_run ON DELETE CASCADE,
  step_name             text NOT NULL,                   -- 'investigate', 'propose_mapping', 'gate:schema_review'
  attempt               int NOT NULL DEFAULT 1,
  status                text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','ready','running','succeeded','failed','waiting_approval','skipped','cancelled')),
  agent                 text,
  input_artifact_ids    uuid[] NOT NULL DEFAULT '{}',
  output_artifact_id    uuid,
  gate_policy_key       text,                            -- autonomy policy rule that decided auto vs human
  decision              text CHECK (decision IN ('auto','human_required')),
  error                 jsonb,
  cost_usd              numeric(12,4),
  tokens_in             bigint,
  tokens_out            bigint,
  started_at            timestamptz,
  finished_at           timestamptz,
  UNIQUE (run_id, step_name, attempt)
);
CREATE INDEX workflow_step_waiting_idx ON workflow.workflow_step (status) WHERE status = 'waiting_approval';

CREATE TABLE workflow.job (
  job_id                bigserial PRIMARY KEY,
  step_id               uuid NOT NULL REFERENCES workflow.workflow_step ON DELETE CASCADE,
  queue                 text NOT NULL DEFAULT 'default', -- 'agents', 'ingest', 'browser'
  status                text NOT NULL DEFAULT 'ready' CHECK (status IN ('ready','claimed','succeeded','failed','dead','waiting')),
  priority              int NOT NULL DEFAULT 0,
  scheduled_at          timestamptz NOT NULL DEFAULT now(),  -- timers and backoff
  attempts              int NOT NULL DEFAULT 0,
  max_attempts          int NOT NULL DEFAULT 5,
  idempotency_key       text NOT NULL UNIQUE,
  payload               jsonb NOT NULL DEFAULT '{}',
  claimed_by            text,
  lease_expires_at      timestamptz,
  heartbeat_at          timestamptz,
  last_error            text,
  created_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz
);
-- the claim query: WHERE status='ready' AND scheduled_at<=now() ORDER BY priority DESC, scheduled_at FOR UPDATE SKIP LOCKED
CREATE INDEX job_claim_idx ON workflow.job (queue, priority DESC, scheduled_at) WHERE status = 'ready';
CREATE INDEX job_lease_idx ON workflow.job (lease_expires_at) WHERE status = 'claimed';

-- One row per host. Workers share it so a published interval is global, not per process.
CREATE TABLE workflow.host_slot (
  host                  text PRIMARY KEY,
  min_interval_ms       int NOT NULL CHECK (min_interval_ms >= 0),
  next_allowed_at       timestamptz NOT NULL DEFAULT now()
);

-- The single completion record for an onboard. One row per workflow run.
CREATE TABLE workflow.completion (
  completion_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id                uuid NOT NULL UNIQUE REFERENCES workflow.workflow_run,
  source_id             uuid REFERENCES registry.source,
  scope_key             text NOT NULL,
  records_loaded        bigint NOT NULL DEFAULT 0,
  records_reported      bigint,
  attachments           jsonb NOT NULL DEFAULT '{}',
  coverage_report_id    uuid,
  parked                jsonb NOT NULL DEFAULT '[]',
  notify_hook           text,
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE workflow.gate_decision (
  gate_decision_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  step_id               uuid NOT NULL REFERENCES workflow.workflow_step,
  decision              text NOT NULL CHECK (decision IN ('approve','reject','revise')),
  decided_by            text NOT NULL,                   -- reviewer id or 'policy:auto'
  comment               text,
  decided_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (step_id)
);

CREATE TABLE workflow.gate_metric (                   -- measured accuracy used to promote gates human->auto
  policy_key            text NOT NULL,
  window_end            date NOT NULL,
  decisions             int NOT NULL,
  approved_unedited     int NOT NULL,
  validator_agreement   numeric(5,4) NOT NULL,           -- validator verdict vs human verdict
  post_hoc_incidents    int NOT NULL DEFAULT 0,
  PRIMARY KEY (policy_key, window_end)
);

CREATE TABLE workflow.backfill_checkpoint (         -- resumable full-history (prod) or sample (mock) load
  checkpoint_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id                uuid NOT NULL UNIQUE REFERENCES workflow.workflow_run,
  source_id             uuid NOT NULL REFERENCES registry.source,
  scope_key             text NOT NULL,
  mode                  text NOT NULL CHECK (mode IN ('sample','full_history','reachable_plus_gap_report')),
  cursor                jsonb NOT NULL DEFAULT '{}',     -- source-specific: file/member/line, API offset, portal page
  records_done          bigint NOT NULL DEFAULT 0,
  records_estimated     bigint,
  sample_limit          bigint,                          -- set in sample mode
  last_natural_key      text,
  last_source_timestamp timestamptz,
  status                text NOT NULL DEFAULT 'running' CHECK (status IN ('running','paused','completed','failed','capped')),
  error                 text,
  started_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX backfill_live_idx ON workflow.backfill_checkpoint (source_id, scope_key)
  WHERE status IN ('running','paused');

-- ===================================================================
-- RAW (layer 1): original bytes, content-addressed, and records within them
-- ===================================================================
CREATE TABLE raw.raw_object (
  sha256                text PRIMARY KEY,
  storage_uri           text NOT NULL,                   -- s3://bucket/raw/ab/cd/<sha256> or file://
  byte_size             bigint NOT NULL,
  media_type            text,
  first_seen_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE raw.fetch (
  fetch_id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id             uuid NOT NULL REFERENCES registry.source,
  ingest_run_id         uuid,
  url                   text NOT NULL,
  method                text NOT NULL DEFAULT 'GET',
  fetch_mode            text NOT NULL CHECK (fetch_mode IN ('http','browser')),
  http_status           int,
  response_headers      jsonb,
  sha256                text REFERENCES raw.raw_object,
  page_signature        text,                            -- DOM/selector hash for drift detection
  fetched_at            timestamptz NOT NULL DEFAULT now(),
  from_cache            boolean NOT NULL DEFAULT false
);
CREATE INDEX fetch_source_time_idx ON raw.fetch (source_id, fetched_at DESC);

CREATE TABLE raw.ingest_run (
  ingest_run_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  integration_version_id uuid NOT NULL REFERENCES registry.integration_version,
  workflow_run_id       uuid REFERENCES workflow.workflow_run,
  mode                  text NOT NULL CHECK (mode IN ('sandbox','shadow','production')),
  started_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz,
  stats                 jsonb NOT NULL DEFAULT '{}',     -- counts, null rates, enum sets, schema hash
  status                text NOT NULL DEFAULT 'running'
);

CREATE TABLE raw.source_record (
  source_record_id      bigserial PRIMARY KEY,
  source_id             uuid NOT NULL REFERENCES registry.source,
  ingest_run_id         uuid NOT NULL REFERENCES raw.ingest_run,
  raw_sha256            text NOT NULL REFERENCES raw.raw_object,
  locator               jsonb NOT NULL,                  -- {"member":"HD.dat","line":1} | {"json_path":"$.filing[3]"} | {"css":"tr:nth-child(4)"}
  record_type           text NOT NULL,                   -- 'HD', 'EN', 'filing', 'els_row'
  natural_key           text NOT NULL,                   -- 'usi:3803867'
  record_sha256         text NOT NULL,                   -- hash of the record bytes (change detection)
  observed_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX source_record_key_idx ON raw.source_record (source_id, record_type, natural_key);
CREATE INDEX source_record_run_idx ON raw.source_record (ingest_run_id);

-- ===================================================================
-- EXTRACTED (layer 2): typed fields in SOURCE vocabulary
-- ===================================================================
CREATE TABLE extracted.extracted_record (
  extracted_record_id   bigserial PRIMARY KEY,
  source_record_id      bigint NOT NULL REFERENCES raw.source_record,
  spec_artifact_id      uuid NOT NULL,                   -- SourceSpecification version used
  entity                text NOT NULL,                   -- spec entity name
  fields                jsonb NOT NULL,                  -- typed values keyed by spec attribute
  pii_fields            text[] NOT NULL DEFAULT '{}',    -- from spec PII tags
  parse_status          text NOT NULL CHECK (parse_status IN ('ok','warning','error')),
  parse_messages        jsonb,
  extracted_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_record_id, spec_artifact_id)
);
CREATE INDEX extracted_fields_gin ON extracted.extracted_record USING gin (fields jsonb_path_ops);

-- ===================================================================
-- EVIDENCE / PROVENANCE (layer 6)
-- ===================================================================
CREATE TABLE evidence.provenance (
  provenance_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id             uuid NOT NULL REFERENCES registry.source,
  source_record_id      bigint REFERENCES raw.source_record,
  extracted_record_id   bigint REFERENCES extracted.extracted_record,
  document_span_id      uuid,                            -- -> doc.document_span
  integration_version_id uuid REFERENCES registry.integration_version,
  mapping_artifact_id   uuid,
  extraction_method     text NOT NULL CHECK (extraction_method IN ('template_bulk','template_rest','template_html','template_browser','document_parse','ocr','vision','llm_extraction','human','plugin')),
  model                 text,                            -- set when llm_extraction
  source_identifier     text,                            -- original id in the source, e.g. 'usi:3803867'
  source_published_at   timestamptz,                     -- when the authority published it
  legal_effective_at    timestamptz,                     -- legal effective date, when applicable
  extracted_at          timestamptz NOT NULL,
  ingested_at           timestamptz NOT NULL DEFAULT now(),
  confidence            numeric(4,3) NOT NULL DEFAULT 1.0,
  validation_status     text NOT NULL DEFAULT 'pending' CHECK (validation_status IN ('pending','validated','failed','human_verified')),
  CHECK (source_record_id IS NOT NULL OR document_span_id IS NOT NULL OR extraction_method = 'human')
);
CREATE INDEX provenance_record_idx ON evidence.provenance (source_record_id);

-- many evidence items per fact version (the link pattern)
CREATE TABLE evidence.fact_evidence (
  fact_table            text NOT NULL,                   -- 'canonical.authorization_v'
  fact_version_id       uuid NOT NULL,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  role                  text NOT NULL DEFAULT 'primary' CHECK (role IN ('primary','supporting','contradicting')),
  PRIMARY KEY (fact_table, fact_version_id, provenance_id)
);
CREATE INDEX fact_evidence_prov_idx ON evidence.fact_evidence (provenance_id);

-- ===================================================================
-- DOCUMENTS: originals preserved independently of extracted records
-- ===================================================================
CREATE TABLE doc.document (
  document_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id             uuid NOT NULL REFERENCES registry.source,
  source_document_ref   text NOT NULL,                   -- ECFS 'id_submission/1', ICFS attachment id
  title                 text,
  doc_kind              text,                            -- 'comment','order','public_notice','exhibit','decision'
  confidentiality       text NOT NULL DEFAULT 'public' CHECK (confidentiality IN ('public','redacted','confidential_withheld')),
  first_seen_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_id, source_document_ref)
);

CREATE TABLE doc.document_version (
  document_version_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id           uuid NOT NULL REFERENCES doc.document,
  raw_sha256            text NOT NULL REFERENCES raw.raw_object,
  source_url            text NOT NULL,
  media_type            text,
  page_count            int,
  language              text,
  text_sha256           text,                            -- sha256 of the active document_text.markdown, if any
  retrieved_at          timestamptz NOT NULL,
  UNIQUE (document_id, raw_sha256)
);

CREATE TABLE doc.document_span (                    -- citable evidence location (legacy + chunk-backed)
  document_span_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_version_id   uuid NOT NULL REFERENCES doc.document_version,
  page                  int,
  section               text,
  paragraph             int,
  char_start            int,
  char_end              int,
  quote                 text,
  bbox_x0               numeric,                       -- PDF user-space points; filled when a chunk locator exists
  bbox_y0               numeric,
  bbox_x1               numeric,
  bbox_y1               numeric
);

-- Per-page quality: decides native text vs OCR vs Grok vision for each page
CREATE TABLE doc.document_page (
  document_version_id   uuid NOT NULL REFERENCES doc.document_version,
  page                  int NOT NULL CHECK (page >= 1),
  width_pt              numeric,
  height_pt             numeric,
  native_char_count     int,
  image_area_ratio      numeric(4,3),                  -- fraction of the page covered by images
  text_coverage         numeric(4,3),                  -- 0-1
  is_scanned            boolean,
  ocr_needed            boolean NOT NULL DEFAULT false,
  method_used           text CHECK (method_used IN ('native','ocr','vision','skipped')),
  native_quality        numeric(4,3),
  ocr_confidence        numeric(4,3),                  -- mean OCR confidence when method is ocr
  issues                text[] NOT NULL DEFAULT '{}',  -- 'empty','garbled','low_confidence','cid_font'
  PRIMARY KEY (document_version_id, page)
);

-- Extracted Markdown; re-extraction inserts a new row and supersedes the old one (never UPDATE of markdown)
CREATE TABLE doc.document_text (
  document_text_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_version_id   uuid NOT NULL REFERENCES doc.document_version,
  extractor             text NOT NULL,                 -- 'docling','pymupdf','pdfplumber','ocrmypdf','tesseract','grok_vision','hybrid'
  extractor_version     text NOT NULL,
  method                text NOT NULL CHECK (method IN ('native','ocr','vision','hybrid')),
  role                  text NOT NULL DEFAULT 'candidate' CHECK (role IN ('candidate','active','retired')),
  markdown              text NOT NULL,
  markdown_sha256       text NOT NULL,
  quality_score         numeric(4,3) NOT NULL CHECK (quality_score >= 0 AND quality_score <= 1),
  language              text,
  page_count            int,
  char_count            int,
  reused_from_text_id   uuid REFERENCES doc.document_text, -- same raw sha256 already extracted
  validation_status     text NOT NULL DEFAULT 'pending' CHECK (validation_status IN ('pending','validated','failed','human_verified')),
  created_at            timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz
);
CREATE UNIQUE INDEX one_active_text_per_version
  ON doc.document_text (document_version_id)
  WHERE role = 'active' AND superseded_at IS NULL;
CREATE INDEX document_text_version_idx ON doc.document_text (document_version_id, created_at DESC);
CREATE INDEX document_text_sha_idx ON doc.document_text (markdown_sha256);

CREATE TABLE doc.document_text_chunk (
  chunk_id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_text_id      uuid NOT NULL REFERENCES doc.document_text ON DELETE CASCADE,
  document_version_id   uuid NOT NULL REFERENCES doc.document_version,
  ordinal               int NOT NULL,
  page_start            int NOT NULL,
  page_end              int NOT NULL,
  heading_path          text[] NOT NULL DEFAULT '{}',  -- e.g. {Notice,"II. Discussion"}
  char_start            int NOT NULL,                  -- offsets into document_text.markdown
  char_end              int NOT NULL,
  markdown              text NOT NULL,
  tsv                   tsvector GENERATED ALWAYS AS (to_tsvector('simple', markdown)) STORED,
  embedding             vector(1024),                  -- placeholder dim; Phase 4 bake-off chooses the model
  embedding_model       text,
  language              text,
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_text_id, ordinal)
);
CREATE INDEX document_text_chunk_tsv_idx ON doc.document_text_chunk USING gin (tsv);
CREATE INDEX document_text_chunk_embedding_idx ON doc.document_text_chunk USING hnsw (embedding vector_cosine_ops);
CREATE INDEX document_text_chunk_pages_idx ON doc.document_text_chunk (document_version_id, page_start);

CREATE TABLE doc.document_text_chunk_loc (         -- page/bbox in the original, for citations
  chunk_id              uuid NOT NULL REFERENCES doc.document_text_chunk ON DELETE CASCADE,
  loc_ordinal           int NOT NULL,
  page                  int NOT NULL,
  x0                    numeric NOT NULL,
  y0                    numeric NOT NULL,
  x1                    numeric NOT NULL,
  y1                    numeric NOT NULL,            -- PDF user space, points
  PRIMARY KEY (chunk_id, loc_ordinal)
);

ALTER TABLE doc.document_span
  ADD COLUMN document_text_chunk_id uuid REFERENCES doc.document_text_chunk;

ALTER TABLE evidence.provenance
  ADD CONSTRAINT provenance_span_fk FOREIGN KEY (document_span_id) REFERENCES doc.document_span;

-- ===================================================================
-- CANONICAL (layer 3): identity + bitemporal versions per core concept
-- ===================================================================
CREATE TABLE canonical.entity (                     -- stable identity for any canonical thing
  entity_id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  concept_key           text NOT NULL REFERENCES ontology.concept,
  jurisdiction_code     text NOT NULL REFERENCES registry.jurisdiction,
  authority_id          uuid REFERENCES registry.authority,
  created_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX entity_concept_idx ON canonical.entity (concept_key);

-- Shared bitemporal column pattern (repeated per versioned table):
--   version_id uuid PK, entity_id uuid -> canonical.entity,
--   valid_from timestamptz, valid_to timestamptz NULL,
--   recorded_at timestamptz, superseded_at timestamptz NULL,
--   provenance_id uuid NOT NULL -> evidence.provenance,
--   EXCLUDE (entity_id =, valid range &&, recorded range &&)

CREATE TABLE canonical.party_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  party_kind            text NOT NULL CHECK (party_kind IN ('person','organization','government_body','unknown')),
  display_name          text NOT NULL,
  normalized_name       text NOT NULL,
  address               jsonb,                           -- PII for persons; tagged
  is_pii                boolean NOT NULL DEFAULT false,
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);
CREATE INDEX party_name_trgm ON canonical.party_v USING gin (normalized_name gin_trgm_ops) WHERE superseded_at IS NULL;

CREATE TABLE canonical.authorization_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  subtype               text NOT NULL CHECK (subtype IN ('license','special_temporary_authority','registration','lease','permit','grant','other')),
  service               text,                            -- 'microwave', 'experimental', 'space_station'
  status                text NOT NULL,                   -- canonical status vocabulary
  source_status         text,                            -- source-native status value
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);
CREATE INDEX authorization_current_idx ON canonical.authorization_v (entity_id) WHERE superseded_at IS NULL;

CREATE TABLE canonical.filing_v (                   -- Application is a Filing subtype
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  filing_kind           text NOT NULL CHECK (filing_kind IN ('application','comment','reply','ex_parte','pleading','letter','notice','order','other')),
  application_action    text,                            -- for applications: new, modify, renew, assign, transfer, sta, amend
  submitted_at          timestamptz,
  received_at           timestamptz,
  disseminated_at       timestamptz,
  status                text,
  is_mass_duplicate     boolean NOT NULL DEFAULT false,  -- ECFS express-comment campaigns
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  CHECK (filing_kind = 'application' OR application_action IS NULL),
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);
CREATE INDEX filing_kind_idx ON canonical.filing_v (filing_kind, received_at) WHERE superseded_at IS NULL;

CREATE TABLE canonical.proceeding_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  proceeding_kind       text NOT NULL CHECK (proceeding_kind IN ('rulemaking','adjudication','inquiry','docket_other')),
  title                 text NOT NULL,
  status                text,
  opened_at             timestamptz,
  closed_at             timestamptz,
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);

CREATE TABLE canonical.asset_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  asset_kind            text NOT NULL CHECK (asset_kind IN ('radio_station','fixed_link','earth_station','space_station','submarine_cable','experiment','other')),
  name                  text,
  location              jsonb,                           -- lat/lon, address, orbital slot
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);

CREATE TABLE canonical.spectrum_assignment_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  freq_low_hz           numeric(20,3),
  freq_high_hz          numeric(20,3),
  emission_designator   text,
  power_w               numeric(18,6),
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (entity_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);

CREATE TABLE canonical.event_v (                    -- Action/Event: grant, dismissal, NPRM, public notice
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  event_kind            text NOT NULL,
  occurred_at           timestamptz NOT NULL,
  description           text,
  attrs                 jsonb NOT NULL DEFAULT '{}',
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance
);
-- (condition_v, rule_citation, document links follow the same pattern; summarized in the design page)

CREATE TABLE canonical.identifier (
  identifier_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  scheme                text NOT NULL,                   -- 'fcc.frn', 'fcc.call_sign', 'fcc.uls_usi', 'fcc.icfs_file_number', 'fcc.docket'
  value                 text NOT NULL,
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance
);
CREATE INDEX identifier_lookup_idx ON canonical.identifier (scheme, value) WHERE superseded_at IS NULL;
CREATE INDEX identifier_entity_idx ON canonical.identifier (entity_id);

-- ---- Source / jurisdiction extension tables (typed, bitemporal, 1:1 with a core version) ----
CREATE TABLE canonical.ext_fcc_uls_license_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.authorization_v,
  uls_usi               bigint NOT NULL,
  radio_service_code    text NOT NULL,                   -- 'CF','MG','UU',...
  ebf_number            text,
  grant_date            date,
  expired_date          date,
  cancellation_date     date,
  extra                 jsonb NOT NULL DEFAULT '{}'      -- declared variable attributes only
);
CREATE INDEX ext_uls_usi_idx ON canonical.ext_fcc_uls_license_v (uls_usi);

CREATE TABLE canonical.ext_fcc_uls_fixed_link_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.asset_v,
  location_number       int,
  path_number           int,
  tx_lat                numeric(9,6), tx_lon numeric(9,6),
  rx_lat                numeric(9,6), rx_lon numeric(9,6),
  extra                 jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE canonical.ext_fcc_els_license_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.authorization_v,
  els_file_number       text NOT NULL,                   -- 'NNNN-EX-CN-YYYY'
  license_type          text NOT NULL CHECK (license_type IN ('conventional','program','medical','compliance','broadcast','sta')),
  purpose_of_operation  text,
  extra                 jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE canonical.ext_fcc_els_experiment_v (     -- child experiments under a program license
  version_id            uuid PRIMARY KEY REFERENCES canonical.asset_v,
  experiment_id         text NOT NULL,                   -- 'WA3XEU-6'
  operating_freqs       text,
  notification_status   text,
  extra                 jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE canonical.ext_fcc_icfs_filing_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.filing_v,
  icfs_file_number      text NOT NULL,                   -- 'SAT-LOA-20261119-00459'
  subsystem             text NOT NULL CHECK (subsystem IN ('SAT','SES','ITC','SCL')),
  filing_type_code      text NOT NULL,                   -- 'LOA','MOD','STA','AMD','PDR'
  pleading_number       text,                            -- 'PC0118172'
  public_notice_report  text,                            -- 'SAT-02060'
  extra                 jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE canonical.ext_fcc_ecfs_filing_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.filing_v,
  id_submission         text NOT NULL,
  submission_type       text NOT NULL,                   -- 'COMMENT','NOTICE OF EXPARTE',...
  express_comment       boolean NOT NULL,
  viewing_status        text,
  filer_names_raw       text[] NOT NULL DEFAULT '{}',    -- free text, no FRN
  text_dedup_hash       text,                            -- mass-comment clustering
  extra                 jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX ext_ecfs_dedup_idx ON canonical.ext_fcc_ecfs_filing_v (text_dedup_hash);

CREATE TABLE canonical.ext_fcc_ecfs_proceeding_v (
  version_id            uuid PRIMARY KEY REFERENCES canonical.proceeding_v,
  docket_name           text NOT NULL,                   -- '17-108'
  id_proceeding         bigint NOT NULL,
  bureau_code           text,
  flag_rulemaking_or_docket text,
  linked_callsign       text,
  linked_file_number    text,
  extra                 jsonb NOT NULL DEFAULT '{}'
);

-- ===================================================================
-- GRAPH (layer 4): typed, bitemporal relationships
-- ===================================================================
CREATE TABLE graph.relationship_v (
  version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  relationship_id       uuid NOT NULL,                   -- stable id across versions
  rel_type              text NOT NULL REFERENCES ontology.rel_type,
  from_entity_id        uuid NOT NULL REFERENCES canonical.entity,
  to_entity_id          uuid NOT NULL REFERENCES canonical.entity,
  role_detail           text,                            -- 'licensee', 'contact', 'law_firm'
  confidence            numeric(4,3) NOT NULL DEFAULT 1.0,
  basis                 text NOT NULL CHECK (basis IN ('documented','observed','inferred')),
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  EXCLUDE USING gist (relationship_id WITH =, tstzrange(valid_from, valid_to) WITH &&, tstzrange(recorded_at, superseded_at) WITH &&)
);
CREATE INDEX rel_from_idx ON graph.relationship_v (from_entity_id, rel_type) WHERE superseded_at IS NULL;
CREATE INDEX rel_to_idx ON graph.relationship_v (to_entity_id, rel_type) WHERE superseded_at IS NULL;

-- ===================================================================
-- INTERPRETATIONS (layer 5)
-- ===================================================================
CREATE TABLE graph.interpretation (
  interpretation_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  subject_entity_id     uuid REFERENCES canonical.entity,
  claim                 text NOT NULL,
  model                 text NOT NULL,
  prompt_hash           text NOT NULL,
  confidence            numeric(4,3) NOT NULL,
  status                text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','accepted','rejected','superseded')),
  evidence_provenance_ids uuid[] NOT NULL,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz
);

-- ===================================================================
-- RESOLUTION: reversible same_as assertions over clusters
-- ===================================================================
CREATE TABLE resolution.cluster (
  cluster_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  concept_key           text NOT NULL REFERENCES ontology.concept,
  representative_entity_id uuid REFERENCES canonical.entity,
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE resolution.assertion (
  assertion_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_a              uuid NOT NULL REFERENCES canonical.entity,
  entity_b              uuid NOT NULL REFERENCES canonical.entity,
  decision              text NOT NULL CHECK (decision IN ('same_as','not_same_as','related','unresolved')),
  score                 numeric(5,4) NOT NULL,
  features              jsonb NOT NULL,
  match_artifact_id     uuid NOT NULL,                   -- EntityMatchProposal
  decided_by            text NOT NULL,                   -- 'policy:auto_exact_frn' or reviewer
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,                     -- revoking a merge = superseding the assertion
  CHECK (entity_a < entity_b)
);
CREATE UNIQUE INDEX assertion_current_pair ON resolution.assertion (entity_a, entity_b) WHERE superseded_at IS NULL;

CREATE TABLE resolution.cluster_member (
  cluster_id            uuid NOT NULL REFERENCES resolution.cluster,
  entity_id             uuid NOT NULL REFERENCES canonical.entity,
  via_assertion_id      uuid REFERENCES resolution.assertion,
  recorded_at           timestamptz NOT NULL DEFAULT now(),
  superseded_at         timestamptz,
  PRIMARY KEY (cluster_id, entity_id, recorded_at)
);

-- ===================================================================
-- QUALITY and SEARCH
-- ===================================================================
-- Produced at the end of backfill, and whenever an attachment host is blocked
-- or its harvest is unfinished. A source with attachments reports total,
-- downloaded, extracted, OCR'd, and gaps with reasons.
CREATE TABLE quality.coverage_report (
  coverage_report_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  artifact_id           uuid,                            -- CoverageReport artifact
  run_id                uuid REFERENCES workflow.workflow_run,
  source_id             uuid NOT NULL REFERENCES registry.source,
  scope_key             text NOT NULL,
  history_mode          text NOT NULL CHECK (history_mode IN ('sample','full_history','reachable_plus_gap_report')),
  generated_at          timestamptz NOT NULL DEFAULT now(),
  reachable_summary     jsonb NOT NULL DEFAULT '{}',     -- what was loaded
  gaps                  jsonb NOT NULL DEFAULT '[]'      -- [{what, why, host, stance, http_status, attachments}]
);

CREATE TABLE quality.validation_report (

  validation_report_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  artifact_id           uuid NOT NULL,                   -- ValidationReport artifact
  subject_artifact_id   uuid NOT NULL,
  verdict               text NOT NULL CHECK (verdict IN ('pass','pass_with_warnings','fail')),
  metrics               jsonb NOT NULL,
  returned_to           text,
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE quality.golden_case (
  golden_case_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_key            text NOT NULL,
  kind                  text NOT NULL CHECK (kind IN ('spec_field','mapping_rule','entity_match','qa_question','drift_fixture')),
  input                 jsonb NOT NULL,
  expected              jsonb NOT NULL,
  created_by            text NOT NULL
);

CREATE TABLE search.chunk (                        -- entity cards; document retrieval uses doc.document_text_chunk
  chunk_id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind                  text NOT NULL CHECK (kind IN ('document_span','document_text_chunk','entity_card')),
  document_span_id      uuid REFERENCES doc.document_span,
  document_text_chunk_id uuid REFERENCES doc.document_text_chunk,
  entity_id             uuid REFERENCES canonical.entity,
  provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
  jurisdiction_code     text NOT NULL REFERENCES registry.jurisdiction,
  language              text NOT NULL DEFAULT 'en',
  body                  text NOT NULL,
  tsv                   tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED,
  embedding             vector(1024),                    -- dimension fixed per embedding model; re-embed on change
  embedding_model       text,
  created_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chunk_tsv_idx ON search.chunk USING gin (tsv);
CREATE INDEX chunk_embedding_idx ON search.chunk USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunk_filter_idx ON search.chunk (jurisdiction_code, kind);

-- ===================================================================
-- AUDIT
-- ===================================================================
CREATE TABLE audit.event (
  audit_id              bigserial PRIMARY KEY,
  actor                 text NOT NULL,                   -- agent:<name>, human:<id>, policy:<key>, system
  action                text NOT NULL,                   -- 'gate.approve','integration.activate','policy.promote','llm.call'
  subject               text NOT NULL,
  detail                jsonb NOT NULL DEFAULT '{}',
  occurred_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_subject_idx ON audit.event (subject, occurred_at DESC);

CREATE TABLE audit.agent_run (                     -- one invocation of AgentRunner (xAI API, Grok CLI, or fixture)
  agent_run_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  step_id               uuid REFERENCES workflow.workflow_step,
  runtime               text NOT NULL CHECK (runtime IN ('xai_api','grok_cli','fixture')),
  agent                 text NOT NULL,
  agent_version         text,
  working_dir           text,
  timeout_seconds       int,
  exit_code             int,                           -- process status when runtime is grok_cli; semantics to-confirm
  logs_sha256           text REFERENCES raw.raw_object,
  artifact_id           uuid,
  tokens_in             bigint,
  tokens_out            bigint,
  duration_ms           int,
  error                 text,
  started_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz
);
CREATE INDEX agent_run_step_idx ON audit.agent_run (step_id);

CREATE TABLE audit.llm_call (
  llm_call_id           bigserial PRIMARY KEY,
  provider              text NOT NULL,                   -- 'xai'
  model                 text NOT NULL,
  workflow_step_id      uuid REFERENCES workflow.workflow_step,
  prompt_hash           text NOT NULL,
  tokens_in             int, tokens_out int,
  latency_ms            int,
  status                text NOT NULL,                   -- 'ok','rate_limited','error','schema_invalid'
  occurred_at           timestamptz NOT NULL DEFAULT now()
);

-- ===================================================================
-- Example query: what was legally true on :D as the platform knew it on :K
-- SELECT a.*, e.uls_usi
--   FROM canonical.authorization_v a
--   JOIN canonical.ext_fcc_uls_license_v e USING (version_id)
--  WHERE tstzrange(a.valid_from, a.valid_to) @> :D::timestamptz
--    AND tstzrange(a.recorded_at, a.superseded_at) @> :K::timestamptz;
