-- Smoke test for schema.sql: seeds one ULS microwave license, a correction (bitemporal),
-- an overlapping-belief violation (must fail), and the SKIP LOCKED job claim.
\set ON_ERROR_STOP 1
BEGIN;
INSERT INTO registry.jurisdiction (jurisdiction_code, name, data_protection_regime) VALUES ('US','United States','sectoral');
INSERT INTO registry.authority (authority_id, jurisdiction_code, name, short_name) VALUES ('00000000-0000-0000-0000-0000000000a1','US','Federal Communications Commission','FCC');
INSERT INTO registry.source (source_id, source_key, authority_id, name, source_type) VALUES ('00000000-0000-0000-0000-0000000000b1','fcc.uls','00000000-0000-0000-0000-0000000000a1','Universal Licensing System','licensing_db');
INSERT INTO ontology.ontology_version (version, change_summary) VALUES ('0.1.0','seed core');
INSERT INTO ontology.concept (concept_key, definition, canonical_table, introduced_in) VALUES ('Authorization','A grant of legal permission','canonical.authorization_v','0.1.0');
INSERT INTO canonical.entity (entity_id, concept_key, jurisdiction_code) VALUES ('00000000-0000-0000-0000-0000000000c1','Authorization','US');
INSERT INTO evidence.provenance (provenance_id, source_id, extraction_method, extracted_at, source_identifier)
  VALUES ('00000000-0000-0000-0000-0000000000d1','00000000-0000-0000-0000-0000000000b1','human', now(), 'usi:demo');
-- belief v1 recorded 2026-12-01
INSERT INTO canonical.authorization_v (version_id, entity_id, subtype, service, status, valid_from, valid_to, recorded_at, provenance_id)
  VALUES ('00000000-0000-0000-0000-0000000000e1','00000000-0000-0000-0000-0000000000c1','license','microwave','active','2026-01-01','2036-01-01','2026-12-01','00000000-0000-0000-0000-0000000000d1');
-- correction: close v1 belief, record v2 on 2026-12-05 (license actually cancelled 2026-11-30)
UPDATE canonical.authorization_v SET superseded_at = '2026-12-05' WHERE version_id = '00000000-0000-0000-0000-0000000000e1';
INSERT INTO canonical.authorization_v (entity_id, subtype, service, status, valid_from, valid_to, recorded_at, provenance_id)
  VALUES ('00000000-0000-0000-0000-0000000000c1','license','microwave','cancelled','2026-01-01','2026-11-30','2026-12-05','00000000-0000-0000-0000-0000000000d1');
-- as known on 2026-12-02 vs now
SELECT 'known_2026-12-02' AS q, status FROM canonical.authorization_v
 WHERE tstzrange(valid_from, valid_to) @> '2026-06-01'::timestamptz AND tstzrange(recorded_at, superseded_at) @> '2026-12-02'::timestamptz;
SELECT 'known_now' AS q, status, valid_to FROM canonical.authorization_v
 WHERE tstzrange(valid_from, valid_to) @> '2026-06-01'::timestamptz AND superseded_at IS NULL;
SAVEPOINT s1;
\set ON_ERROR_STOP 0
-- overlapping belief for the same entity and valid range must be rejected
INSERT INTO canonical.authorization_v (entity_id, subtype, status, valid_from, recorded_at, provenance_id)
  VALUES ('00000000-0000-0000-0000-0000000000c1','license','active','2026-03-01','2026-12-06','00000000-0000-0000-0000-0000000000d1');
\set ON_ERROR_STOP 1
ROLLBACK TO SAVEPOINT s1;
-- workflow claim
INSERT INTO workflow.workflow_run (run_id, workflow_type, workflow_version, state, idempotency_key) VALUES ('00000000-0000-0000-0000-0000000000f1','onboard_source','2.0.0','INVESTIGATING','demo-run');
INSERT INTO workflow.workflow_step (step_id, run_id, step_name, status) VALUES ('00000000-0000-0000-0000-0000000000f2','00000000-0000-0000-0000-0000000000f1','investigate','ready');
INSERT INTO workflow.job (step_id, queue, idempotency_key) VALUES ('00000000-0000-0000-0000-0000000000f2','agents','demo-run:investigate:1');
WITH next AS (
  SELECT job_id FROM workflow.job WHERE queue='agents' AND status='ready' AND scheduled_at <= now()
  ORDER BY priority DESC, scheduled_at LIMIT 1 FOR UPDATE SKIP LOCKED)
UPDATE workflow.job j SET status='claimed', claimed_by='worker-1', attempts=attempts+1,
       lease_expires_at=now()+interval '5 minutes', heartbeat_at=now()
  FROM next WHERE j.job_id = next.job_id RETURNING j.job_id, j.status, j.claimed_by;

-- document markdown extract: write, cite via bbox, re-extract (never overwrite), one active at a time
INSERT INTO raw.raw_object (sha256, storage_uri, byte_size, media_type)
  VALUES (repeat('ab', 32), 's3://regintel-raw/ab/' || repeat('ab', 32), 2048, 'application/pdf');
INSERT INTO doc.document (document_id, source_id, source_document_ref, title, doc_kind)
  VALUES ('00000000-0000-0000-0000-0000000000a2','00000000-0000-0000-0000-0000000000b1','demo/1','Demo exhibit','exhibit');
INSERT INTO doc.document_version (document_version_id, document_id, raw_sha256, source_url, media_type, page_count, retrieved_at)
  VALUES ('00000000-0000-0000-0000-0000000000a3','00000000-0000-0000-0000-0000000000a2',repeat('ab', 32),'https://example.invalid/demo.pdf','application/pdf',2,'2026-12-05');
INSERT INTO doc.document_page (document_version_id, page, native_char_count, text_coverage, is_scanned, ocr_needed, method_used, native_quality)
  VALUES ('00000000-0000-0000-0000-0000000000a3',1,400,0.90,false,false,'native',0.95),
         ('00000000-0000-0000-0000-0000000000a3',2,0,0.00,true,true,'ocr',0.10);
INSERT INTO doc.document_text (document_text_id, document_version_id, extractor, extractor_version, method, role, markdown, markdown_sha256, quality_score, language, page_count, char_count, validation_status)
  VALUES ('00000000-0000-0000-0000-0000000000a4','00000000-0000-0000-0000-0000000000a3','hybrid','0.1.0','hybrid','active',
          E'# Exhibit\n\nNative paragraph.\n\n## Table\n\n| A | B |\n|---|---|\n| 1 | 2 |\n','cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',0.88,'en',2,60,'validated');
INSERT INTO doc.document_text_chunk (chunk_id, document_text_id, document_version_id, ordinal, page_start, page_end, heading_path, char_start, char_end, markdown)
  VALUES ('00000000-0000-0000-0000-0000000000a5','00000000-0000-0000-0000-0000000000a4','00000000-0000-0000-0000-0000000000a3',
          1,1,1,ARRAY['Exhibit'],0,24,'# Exhibit\n\nNative paragraph.');
INSERT INTO doc.document_text_chunk_loc (chunk_id, loc_ordinal, page, x0, y0, x1, y1)
  VALUES ('00000000-0000-0000-0000-0000000000a5',1,1,72,400,540,720);
SELECT 'active_md' AS q, role, method, quality_score FROM doc.document_text
 WHERE document_version_id='00000000-0000-0000-0000-0000000000a3' AND role='active' AND superseded_at IS NULL;
-- re-extraction: close the old row, insert a new active version (markdown is never UPDATEd)
UPDATE doc.document_text SET role='retired', superseded_at=now()
 WHERE document_text_id='00000000-0000-0000-0000-0000000000a4';
INSERT INTO doc.document_text (document_version_id, extractor, extractor_version, method, role, markdown, markdown_sha256, quality_score, page_count, char_count)
  VALUES ('00000000-0000-0000-0000-0000000000a3','docling','0.2.0','native','active',E'# Exhibit\n\nImproved.','dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',0.93,2,20);
SELECT 'after_reextract' AS q, extractor, role, superseded_at IS NULL AS current
  FROM doc.document_text WHERE document_version_id='00000000-0000-0000-0000-0000000000a3' ORDER BY created_at;
SAVEPOINT s2;
\set ON_ERROR_STOP 0
-- a second active text for the same version must be rejected
INSERT INTO doc.document_text (document_version_id, extractor, extractor_version, method, role, markdown, markdown_sha256, quality_score, page_count, char_count)
  VALUES ('00000000-0000-0000-0000-0000000000a3','pymupdf','1.0','native','active','x','eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',0.5,2,1);
\set ON_ERROR_STOP 1
ROLLBACK TO SAVEPOINT s2;

INSERT INTO workflow.backfill_checkpoint (run_id, source_id, scope_key, mode, cursor, records_done, sample_limit, status)
  VALUES ('00000000-0000-0000-0000-0000000000f1','00000000-0000-0000-0000-0000000000b1','uls.microwave','sample',
          '{"member":"HD.dat","line":10}',10,25,'running');
SELECT 'backfill' AS q, mode, records_done, sample_limit FROM workflow.backfill_checkpoint;

-- Phase 3: access observations (box 403 vs vm) and robots stance
INSERT INTO registry.access_observation (source_id, host, url, egress, http_status, outcome, note)
  VALUES ('00000000-0000-0000-0000-0000000000b1','apps.fcc.gov','https://apps.fcc.gov/oetcf/els/rss/NewGrants.cfm','box',403,'http_block','Akamai'),
         ('00000000-0000-0000-0000-0000000000b1','api-prod.fcc.gov',NULL,'box',200,'ok',NULL);
SELECT 'access_obs' AS q, host, egress, http_status, outcome FROM registry.access_observation ORDER BY access_observation_id;
SAVEPOINT s3;
\set ON_ERROR_STOP 0
-- unknown egress must be rejected
INSERT INTO registry.access_observation (source_id, host, egress, outcome) VALUES ('00000000-0000-0000-0000-0000000000b1','x','proxy_rotation','ok');
\set ON_ERROR_STOP 1
ROLLBACK TO SAVEPOINT s3;

-- Phase 3 decisions (5 Dec 2026): recorded robots override + coverage gap report
INSERT INTO registry.robots_override (source_id, scope_key, approver, approved_at, reason, max_requests_per_min, max_concurrency, min_delay_ms, scope)
  VALUES ('00000000-0000-0000-0000-0000000000b1','icfs.sat','Jason','2026-12-05',
          'public regulatory records, UI-equivalent access only',6,1,10000,'ui_equivalent_only');
SELECT 'robots_override' AS q, approver, approved_at, max_requests_per_min FROM registry.robots_override;

INSERT INTO quality.coverage_report (source_id, scope_key, history_mode, reachable_summary, gaps)
  VALUES ('00000000-0000-0000-0000-0000000000b1','ecfs.docket.23-320','full_history',
          '{"filings":577}',
          '[{"what":"filer-uploaded documents at www.fcc.gov/ecfs/document","why":"stance browser_download; scripted GET is 403; public UI download is the next step; this example records the gap shape","host":"www.fcc.gov","stance":"browser_download","http_status":403,"attachments":{"total":1,"downloaded":0,"extracted":0,"ocr":0,"gaps":1}}]');
SELECT 'coverage' AS q, history_mode, jsonb_array_length(gaps) AS gaps FROM quality.coverage_report;

SAVEPOINT s4;
\set ON_ERROR_STOP 0
-- override without an approver must be rejected (approver is NOT NULL)
INSERT INTO registry.robots_override (source_id, approver, approved_at, reason, max_requests_per_min, min_delay_ms)
  VALUES ('00000000-0000-0000-0000-0000000000b1',NULL,'2026-12-05','x',6,10000);
\set ON_ERROR_STOP 1
ROLLBACK TO SAVEPOINT s4;
ROLLBACK;
