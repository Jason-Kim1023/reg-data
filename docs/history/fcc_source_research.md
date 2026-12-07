> Frozen 2026-12-07. Research history only. The facts a session follows are `playbooks/sources/fcc.md`.

# FCC pilot source research (Phase 1 input)
Researched 2026-12-05 (America/New_York). Verified = observed directly this session (HTTP probe or fetched page). Unverified = inferred / not confirmed.

## Box-side access note (important for architecture)
- From the box, `curl` to www.fcc.gov, apps.fcc.gov, licensing.fcc.gov, and ECFS document URLs returned **403 (Akamai "Access Denied")**. The same pages loaded via a different fetch provider. data.fcc.gov (ULS bulk) and publicapi.fcc.gov (ECFS API) and fccprod.servicenowservices.com (new ICFS) returned 200 from the box.
- Implication: crawlers need a polite, identifiable UA, rate limiting, and a fallback fetch path; bot protection is a real "source behavior" the Monitoring agent must detect. Do NOT build evasion.

## 1. ULS — Universal Licensing System (Wireless Telecommunications Bureau)
**Access (verified):** bulk public-access zip files on `https://data.fcc.gov/download/pub/uls/`
- Weekly full: `complete/l_<svc>.zip` (licenses) and `complete/a_<svc>.zip` (applications). Observed: `l_amat.zip` 193 MB, Last-Modified Sun 29 Nov 2026 14:08 GMT; `a_amat.zip` 332 MB, Last-Modified Sat 5 Dec 2026 09:59 GMT; `l_LMpriv.zip` 426 MB; `l_micro.zip` 211 MB.
- Daily incrementals: `daily/l_am_<sat|sun|mon|tue|wed|thu|fri>.zip` — six/seven-day rolling sequence, each a few KB–100 KB, regenerated ~13:00 GMT (observed Last-Modified 13:00:11 GMT on consecutive days).
- Doc page: https://www.fcc.gov/wireless/data/public-access-files-database-downloads — lists "Public Access Database Definitions" (effective 03/19/2026), "ULS Database Definitions SQL" (04/17/2025), "ULS Code Definitions" (7/18/2024), "Table Abbreviations and Names" (02/15/2024), radio service code listing (8/9/2024), Introduction to ULS public access files (11/12/2014).
**Format (verified from l_am_fri.zip, created Sat Dec 5 04:00 EST 2026):** pipe-delimited `.dat` files, one per record type, no header row, plus a `counts` file.
- Files in amateur daily: AM, CO, EN, HD, HS, LA, SC (540 HD / 540 EN / 540 AM / 2257 HS / 54 CO / 15 SC / 2 LA rows).
- `HD` (license header) sample: `HD|3803867|0007237947||KM6CAA|A|HA|12/04/2026|12/04/2036|...` → record_type | unique_system_identifier | uls_file_number | ebf_number | call_sign | license_status | radio_service_code | grant_date | expired_date | ...
- `EN` (entity) sample: `EN|254236|||K5YQL|L||CASAVANTES, LOUIS|LOUIS||CASAVANTES|...|914 N STANTON|EL PASO|TX|79902|...` → USI, call sign, entity_type (L = licensee), names, address. FRN field present in EN per data dictionary (position not hand-verified).
- `AM` amateur-specific (operator class), `HS` history (`HS|870023||WA9UKK|10/30/2006|LIREN` = event code + date), `CO` comments, `SC` special conditions, `LA` license attachments.
- Other services add record types (e.g., LO locations, FR frequencies, EM emissions, AN antennas, CP control points…) — **unverified in this session**, from general knowledge of the data dictionary; confirm against the 03/19/2026 definitions.
**Identifiers:** unique_system_identifier (USI, ULS-internal join key across all record types), call sign, ULS file number (application), FRN (10-digit CORES registration number; https://wireless2.fcc.gov/helpfiles/applicationSearch/basic_app_search.html), lease ID, radio service code.
**Auth:** none. **Cadence:** weekly full + daily deltas. Dates MM/DD/YYYY. 
**Limitations/traps:** no header row (positional schema from dictionary); dictionary versions change (03/19/2026 effective) → schema drift; daily files are change sets not snapshots (need upsert/delete semantics by USI); one license = many rows across files; individuals' names/addresses are PII (amateur licensees are mostly individuals).

## 2. ELS — Experimental Licensing System (Office of Engineering & Technology, Part 5)
**Access (verified):** HTML search apps only — https://www.fcc.gov/els (menu: Application Status, Call Sign Search, Generic Search, Point Radius Search, RSS of grants), Generic Search form https://apps.fcc.gov/oetcf/els/reports/GenericSearch.cfm (fields: File Number, Call Sign, FRN, Applicant Name, Purpose of Operation, Comments, disposal/receipt/expiration date ranges, status, application type, license type Program/Medical/Compliance/Conventional). Search help: https://apps.fcc.gov/oetcf/els/help/Help_Search_Form.html. Separate Experiments Notification System (program licenses): https://apps2.fcc.gov/ELSExperiments/pages/login.htm (public search + RSS).
- **No bulk download or API found** (unverified absence). Fjallfoss general license search also returns ELS rows (https://fjallfoss.fcc.gov/General_Menu_Reports/license_search_out.cfm?...).
**Identifiers (verified examples):** file number `NNNN-EX-CN-YYYY` (e.g., 0773-EX-CN-2020, 1448-EX-CN-2022; also `-EX-CR-` seen; help says "fifteen character number"), call sign with "X" (WL2XKS, WE2XBJ), FRN, confirmation number, Experiment ID (e.g., WA3XEU-6), radio service codes XD/XR seen.
**Semantics:** Part 5 experimental authorizations — conventional, program, medical, compliance testing, broadcast experimental, STA (≤6 months) — 47 CFR 5.54 https://www.ecfr.gov/current/title-47/chapter-I/subchapter-A/part-5/subpart-B. Forms 442 (new/mod), 405 (renewal), 702/703 (assignment/transfer). Program licenses have per-experiment notifications (sub-authorizations).
**Auth:** none to search. **Cadence:** live database; RSS for grants. 
**Limitations/traps:** HTML-only (scraping, pagination "Show 10 Records", ColdFusion pages); Akamai 403 to box curl; looks like ULS (call sign, FRN, file number) but is a different system with a different file-number scheme and a license→experiment hierarchy; "Comments"/"Purpose" are free text.

## 3. ICFS — International Communications Filing System (Space Bureau + Office of International Affairs)
**History (verified):** IBFS → ICFS (2023 rule rename, 47 CFR 1.10000–1.10018 https://www.ecfr.gov/on/2026-11-05/title-47/chapter-I/subchapter-A/part-1/subpart-Y). New cloud ICFS on ServiceNow: soft launch June 24, 2025, full July 2, 2025, at https://fccprod.servicenowservices.com/icfs (Public Notice DA 25-510, GN Docket 25-194, https://docs.fcc.gov/public/attachments/DA-25-510A1_Rcd.pdf). Old IBFS open-data export on data.gov last modified 2017 (https://catalog.data.gov/dataset/international-bureau-filing-system-ibfs) — stale.
**Access (verified):** public portal https://www.fcc.gov/icfs renders tables: Recent Public Notices (report numbers like SAT-02060, SES-02918; types Accepted for Filing / Actions Taken), Recent Filings, Recent Actions, Pleadings & Comments (PC numbers e.g., PC0118172, linked to one or more file numbers, with attachments incl. confidential/redacted versions). Paged ("Rows 1 - 20 of 36").
- **No documented public bulk/API found** (unverified). ServiceNow platforms generally have Table/JSON APIs but public access for this instance is unconfirmed — must not assume.
**Identifiers (verified):** file number `<SUBSYS>-<TYPE>-<YYYYMMDD>-<seq>` e.g., SAT-LOA-20261119-00459, SES-STA-20261204-03164, ITC-214-20261203-00359, SCL-RPT-20261202-00176, SES-T/C-20261130-03135; Call Sign/Auth ID (S03249 space station, E202006 earth station, T260096 / ITC 214 auth, S260099 cable, KL92 legacy); pleading number PC#######; public notice report number; FRN (filing tied to FRN per Schedule S demo).
**Subsystems (verified from file numbers):** SAT (space stations; LOA, MOD, STA, AMD, PDR), SES (earth stations; LIC, MOD, RWL, STA, REG, T/C), ITC (international Section 214; 214, AMD, MOD, T/C), SCL (submarine cable landing; LIC, STA, RPT).
**Semantics/traps:** an authorization is often granted via an "Action Taken" public notice (eCFR table cites streamlined 214 & cable landing); amendments (AMD) attach to parent applications; pleadings attach to many file numbers; processing rounds; DOJ/Team Telecom review letters; confidential vs redacted attachments; migration from legacy IBFS may have gaps (ECFS comment on 25-194 complains of ICFS attachment access, filing 103161114815961).

## 4. ECFS — Electronic Comment Filing System
**Access (verified):** REST JSON API `https://publicapi.fcc.gov/ecfs/` — `/filings`, `/filings/{id_submission}`, `/proceedings`, (also Inbox schema). Docs: https://www.fcc.gov/ecfs/help/public_api (OpenAPI 1.0.0). Key from api.data.gov (FAQ https://www.fcc.gov/ecfs/help/ecfs). `DEMO_KEY` worked: header `x-ratelimit-limit: 10` (DEMO_KEY limit; a registered key is higher — api.data.gov default 1,000/hr, **unverified for this API**).
- Query syntax: `proceedings.name=17-108`, `q=` full text with field prefixes (filers.name:, lawfirms.name:, authors.name:, delegated_authority_number:), `date_received=[gte]YYYY-MM-DD[lte]...`, `sort=date_disseminated,DESC`, `limit/offset`.
- **DownloadPlan** (`type=downloadplan`) returns time buckets with suggested API calls (~10k docs each) for bulk extraction; docs warn duplicates possible for huge dockets (17-108). My second call hit DEMO_KEY rate limit, so not re-observed.
- Web UI CSV export capped at 10,000 rows (FAQ). The API also supports **submitting** filings into the official record — the platform must never call write endpoints.
**Filing record (verified, id_submission 103161114815961):** submissiontype {COMMENT, abbreviation CO}, documents[{filename, src https://www.fcc.gov/ecfs/document/<id>/1}], attachments[], proceedings[{id_proceeding, name "25-194", bureau_code, description}], filers[{name}], lawfirms[], authors[], file_number, report_number, date_received, date_submission, date_disseminated, date_last_modified, filingstatus {DISSEMINATED}, viewingstatus {Unrestricted}, express_comment, exparte_or_late_filed, presented_to[], _index "filings.2026.3".
**Proceeding record (verified, 25-194):** id_proceeding 1749760246377, name "25-194", description, bureau {code GN, edocs_bureau_code GEN}, flag_rulemaking_or_docket "D", flag_exparte_allowed, filingStatus OPENALL, comment/reply date windows, date_nprm, date_reporting_and_order, date_commission_decision, applicant_name, callsign, file_number, channel, city (fields that link adjudicatory dockets to licensees/stations), consolidated_proceeding_id, sunshine dates.
**Identifiers:** proceeding name/docket number (YY-NNN, plus RM-/legacy forms — unverified), id_proceeding (numeric), id_submission, DA/FCC numbers (edocs), file_number (cross-link into ULS/ICFS/broadcast), report_number.
**Limitations/traps:** documents download from www.fcc.gov returned 403 to box curl (Akamai) → document fetching may need the alternate path; filer names are free text (no FRN) → entity resolution hard; proceedings are not applications — a docket may be a rulemaking (RM/NPRM) or an adjudication about a license; express comments are mass/duplicate; ex parte notices; filings can be attached to multiple proceedings.

## Third-party mirrors (discovery hints only, never authoritative)
- fcc.report (ULS/ELS/IBFS mirrors), Apify IBFS scraper — useful for the Discovery agent to cross-check coverage, not as sources of record.

## Open/unverified items to resolve in Phase 3
1. Full ULS record-type list per radio service and current field positions (03/19/2026 dictionary).
2. Whether ELS has any bulk export; ELS result paging/HTML stability.
3. Whether new ICFS (ServiceNow) exposes a public JSON/CSV endpoint; terms of use for automated access.
4. ECFS registered-key rate limit; document download path and Akamai behavior; DownloadPlan dedup.
5. Robots.txt / ToS review for all four.


## ECFS large-docket volumes (verified 2026-12-05 via publicapi.fcc.gov aggregations)
Queried `GET /ecfs/filings?proceedings.name={docket}&limit=1` and read `aggregations`.

- **WC 17-108 Restoring Internet Freedom**: 23,982,074 disseminated filings (23,952,024 express comments, 13,614 non-express). Submission types include COMMENT 23,980,207. Filer-name buckets include campaign/placeholder names (e.g. "Net Neutrality"). Official pages: https://www.fcc.gov/ecfs/search/proceedings?q=name:((17-108)) and https://www.fcc.gov/restoring-internet-freedom-comments-wc-docket-no-17-108. The FCC API docs themselves use 17-108 as the DownloadPlan example and warn of possible duplicates on huge dockets.
- **WC 23-320 Safeguarding and Securing the Open Internet**: 52,679 disseminated filings (52,102 express, 577 non-express). https://www.fcc.gov/ecfs/search/proceedings?q=name:((23-320))
- For comparison (not proposed as the large-docket slice): GN 25-133 "Delete, Delete, Delete" 2,614; WC 18-89 supply-chain 1,083.

## ULS microwave weekly file (verified)
- `https://data.fcc.gov/download/pub/uls/complete/l_micro.zip` 211,011,428 bytes, Last-Modified 2026-11-29 14:37:58 GMT (directory listing 09:37:58, which is ET).
- `a_micro.zip` 446,019,449 bytes (applications), directory listing 2026-11-28 08:09:36.
- Microwave radio service group codes are listed at https://www.fcc.gov/wireless/systems-utilities/radio-services (CF Common Carrier Fixed Point-to-Point Microwave, MG Microwave Industrial/Business Pool, UU UMFUS, plus broadcast-auxiliary and other microwave codes). Per-zip record-type inventory was not extracted in this session (file is 211 MB).

## ULS microwave daily delta (verified 2026-12-05 from data.fcc.gov/download/pub/uls/daily/l_mw_fri.zip)
- Daily microwave file is `l_mw_<day>.zip` (weekly full is `complete/l_micro.zip`). `l_mi_<day>` is a different service (ED) — not microwave.
- File created Sat Dec 5 04:01:40 EST 2026; 26,730 rows across 21 record types:
  AN 1518, BC 17, BF 4639, CO 936, CP 34, CS 1, EM 6610, EN 500, FF 2, FR 4662, HD 257, HS 4390, L2 3, LA 114, LO 718, MW 257, PA 758, SC 96, SF 44, SG 768, ir 406.
- HD radio_service_code (pos 7): CF 128, MW 69, MG 39, AS 14, CT 4, TS 2, TI 1. HD has 59 fields; EN has 30 fields.
- EN: pos 6 entity_type (L 257 licensee, CL 242 contact, O 1); pos 8 entity_name; pos 13 phone; pos 14 fax; pos 15 email; pos 16 street; pos 17 city; pos 18 state; pos 19 zip; pos 22 sgin; **pos 23 FRN (10 digits on 246 of 500 rows)**; pos 24 applicant_type_code (C 52, D 44, E 23, G 70, L 66, I 1, blank 244).
- Top licensee names: Cellco Partnership 43, T-Mobile MW LLC 18, Southern Light LLC 17, Uniti Fiber LLC 9 → company-heavy; only 1 EN row with applicant type I (individual). Contact rows (CL) still carry names/phones/emails → PII tags apply.
- Samples: LO (locations: lat/lon DMS, county, structure), PA (paths: Fixed Point-to-Point, receiver call sign), FR (frequencies), EM (emissions e.g. 40M0D7W, 64QAM), AN (antennas). Field semantics for these beyond the visible values remain to confirm against the 19 Mar 2026 dictionary.

---

## Phase 3 hands-on findings (5 Dec 2026, all times ET)

Rule followed: GET only, polite single requests, blocks recorded and never evaded. "Verified" means seen in a response saved under samples/.

### Access matrix (from the box egress)
| Host | Result | Notes |
|---|---|---|
| data.fcc.gov (ULS bulk) | 200 | complete/l_micro.zip 211,011,428 B (counts dated Sun Nov 29 09:37 EST 2026); complete/a_micro.zip 448,240,353 B (Last-Modified Sat 5 Dec 2026 08:47 ET). robots.txt only blocks PiplBot |
| publicapi.fcc.gov (ECFS API) | 200 | DEMO_KEY: x-ratelimit-limit 10, remaining stayed 9 across calls. **Unknown query params are silently ignored** (submissiontype.description=ORDER returned all types). `q=` is full-text and matches mentions |
| docs.fcc.gov (FCC-issued docs) | 200 | HEAD → 405, GET works; robots.txt → 403 |
| www.fcc.gov/ecfs/document/... (filer uploads) | 403 to every automated client on the box network | Akamai. See the 2026-12-06 update |
| apps.fcc.gov, fjallfoss.fcc.gov, apps2.fcc.gov (ELS) | 403 | Akamai (all ELS). Public pages readable via WebFetch (different network); apps.fcc.gov/robots.txt also refuses WebFetch |
| fccprod.servicenowservices.com (ICFS portal) | 200 pages; 401 Table API and CSV/Excel list.do exports | robots.txt `Disallow: /` |
| api-prod.fcc.gov (ICFS attachments) | 200 | `/icfs-attachment/exp/api/v1/<sys_id>` returns the PDF anonymously; robots.txt 403 |

### Update 2026-12-06 — filer-upload harvest on the box network

`www.fcc.gov/ecfs/document` is `browser_download`, pending a re-test from the production VM network. On the box network, Akamai returned 403 to every automated client tried: a plain GET, headless Playwright Chrome, and headed Playwright Chrome under Xvfb with a persistent profile. None of those attempts spoofed a client. Only a hand-driven desktop Chrome session was served. There, docx and txt auto-download, and PDFs open in the viewer, whose Download control saves them. That desktop session is not a harvest mode. Do not imitate it or hide automation.

A browser 403 on a network is a coverage gap for that network. Record each result in `registry.access_observation` with the network in `egress` (`box`, `vm`, and so on). If the production VM network is also 403 to the automated browser, the remedy is an access request to the FCC for an allowlist of a declared bot user-agent and IP, tracked as a human gate. Loading a docket without those attachment texts is not done.

### ULS microwave
- LO has **51 fields on every row** and AN has **38**. Meanings come from FCC dictionary excerpts (read through a search index, because the PDFs are 403 from the box) and match the value shapes in the data:
  - **LO:** 28–35 max lat/lon; 36 NEPA; 37 quiet zone date; **38 tower registration number (ASR, 14.8% populated, sentinel 9999999)**; 39–40 structure heights; 41 structure type; 42 airport ID; 43 location name; 44–48 units; 49–50 status; 51 earth-station agreement.
  - **AN:** 20 HAAT; 21–23 diversity; 24–26 reflector; 27 passive repeater; 28–29 back-to-back gains; 30 location name; 31 passive repeater seq; 32 alt CGSA; 33 path number; 34 line loss; 35–36 status; 37 PSD methodology; 38 max ERP.
  - Sources: public_access_database_definitions_v2.pdf (LO), fcc.gov/file/13762 pa_ddef51 (AN).
  - Re-read the PDF from the VM before sign-off.
- Full weekly file:
  - 21,408,038 physical lines across 39 members; 1.76 GB unzipped.
  - HD has 368,084 licenses: A 165,435, C 133,799, E 48,987, T 19,348, P 515. So the history (cancelled, expired, terminated) is in the full file.
  - HD grant years include 208x/209x on 3 rows (dirty dates).
- **Embedded newlines.** CO, CP, FF, LF, LM, OP, SF, f6 and tp have free text with raw newlines.
  - The `counts` file is `wc -l` physical lines, not records. CP has 74,374 lines but 68,210 records after the join; SF has 122,974 lines and 112,914 records.
  - One SF record has an extra `|` inside its text.
- Cross-source: EN FRN **0025897208** is used under the names "SpaceX", "Space Exploration Technologies Corp" and "Space Exploration Technologies Corporation" (call signs WRWW670, WSJB870, WSEQ681/682…).
- Astranis FRN 0032990756 and the ECFS 23-320 company filers (USTelecom, CTIA, China Mobile entities) are **not** in microwave EN. Cellco matched only "NEP Cellcorp" (a false-positive trap).

### ECFS 23-320
- **Proceeding paths verified:**
  - `bureau.code` / `bureau.name` (WC / Wireline Competition Bureau)
  - `date_proceeding_created` 2023-09-25T15:12:30Z
  - `date_closed` null; `flag_open_close` null; `flag_archived` N
  - `id_proceeding` 1695995125404; `flag_rulemaking_or_docket` D
  - `tags` [Open Internet, Network architecture, Communications Infrastructure]
  - There is no `status` field.
- **Submission types:** `submissiontype.short` = NOTICE while the description = "NOTICE OF EXPARTE". Non-express aggregation (577): NOTICE OF EXPARTE 240, COMMENT 220, REPLY TO COMMENTS 68, LETTER 19, ERRATA 5, ORDER 4, REPLY 4, OTHER 3, COMPLAINT 2, CORRECTION 2.
- **Document hosts:** FCC orders link to docs.fcc.gov (200, plain GET). Filer uploads link to www.fcc.gov/ecfs/document (scripted GET 403; public UI `browser_download`, 2026-12-06).
- **Multi-docket filings:** one filing lists 6 dockets.
- `q=Astranis` returned 10 filings, but only 2 were filed by Astranis Space Technologies Corp. (dockets 25-306, 25-157). The rest only mention it.

### ICFS SAT
- The portal is ServiceNow.
  - Page data comes from `GET /api/now/sp/page?id=ibfs_application_summary&number=<file>`.
  - Lists come from `POST /api/now/sp/widget/842c213f…` with a client-supplied {table, filter, fields}. Tables seen: x_fmc_ibfs_base_table, x_fmc_ibfs_public_notices; pleadings in x_fmc_ibfs_pleadings_and_comments.
  - That widget is effectively a generic query RPC. We only replay what the UI sends. Crafting our own filters needs approval (new hard rule `no_crafted_internal_rpc`).
- Exports: the CSV/Excel links are visible in the UI but return 401, so they need a login.
- Sample: SAT-LOA-20261119-00459 (Astranis, FRN 0032990756, call sign S03249, Pending Review). It has per-FRN (`ibfs_frn_summary`) and per-call-sign pages.
- Two exhibits were downloaded anonymously: System Narrative (14 pages, "Astranis Projects USA LLC") and Schedule S (18 pages, generated by ServiceNow pdfHTML, printed file number DRAFT-SAT-LOA-…).

### ELS
- RSS NewGrants (via WebFetch) covers 11/05–12/04/2026: 291 grants.
  - File types: ST 162, CR 58, CN 52, CM 18, TC 1.
  - Top experiment types: equipment testing 43, fixed radar 29, vehicle radar 25…
- Detail page `GetApplicationInfo.cfm?id_file_num=` shows: File Number, Call Sign, Applicant Name, Receipt Date, Status, Status Date, plus View Filing/Exhibits/Notes/Correspondence/Grant links. **No FRN on the detail table.**
- Generic Search has an FRN field (form method/params unverified).
- Experiments Notification System: public search is described, but registration needs a login.
- SpaceX appears as 4 different applicant strings in one month, including the typo "Space Explorations Technologies" and the affiliate "Space Exploration Holdings, LLC".

### Document extraction test (pymupdf + pdfplumber; no OCR engine on the box)
| File | Pages | Chars | Low-text pages (<200 chars) | Image ratio max | Tables (first 40 pp) | Producer |
|---|---|---|---|---|---|---|
| ECFS DA-25-613A1.pdf | 5 | 15,199 | 0 | 0 | 0 | Aspose.Words |
| ECFS DA-25-613A1_Rcd.pdf | 5 | 15,219 | 0 | 0 | 0 | iText 2.1.7 |
| ECFS FCC-24-52A1.pdf (the 23-320 Order) | 512 | 2,354,872 | 0 | 0.23 | 6 | Aspose.Words |
| ICFS System Narrative | 14 | 26,254 | 0 | 0 | 15 | macOS Quartz |
| ICFS Schedule S | 18 | 44,451 | 0 | 0 | 29 | iText/pdfHTML (ServiceNow) |
- Result: all tested documents are born-digital, so OCR is not needed for them.
- Scans are expected among filer uploads. The extract ladder is native text, then ocrmypdf/Tesseract, then audited vision. The OCR share there is unmeasured until `browser_download` runs.
- `_Rcd` is a second rendering of the same order (FCC Record pagination). Keep it as an alternate rendition of one document, not as a duplicate document.

### Cross-source links (verified)
1. **SpaceX across ULS, ELS and ECFS (name-level):**
   - ULS EN FRN 0025897208 ("SpaceX" / "Space Exploration Technologies Corp[oration]").
   - ELS 1995-EX-ST-2026, call sign WA8XZC, "Space Exploration Technologies Corp. (SpaceX)", granted 12/04/2026.
   - ECFS filing 26110079690, docket 24-30, filer "Space Exploration Technologies Corp.".
   - FRN is confirmed only inside ULS. ELS/ECFS show no FRN, so the merge is a scored or human decision.
2. **Astranis across ICFS and ECFS:**
   - ICFS SAT-LOA-20261119-00459: FRN 0032990756; narrative names "Astranis Projects USA LLC".
   - ECFS: "Astranis Space Technologies Corp." filed in 25-306 and 25-157.
   - These are affiliates, not one legal entity, so the right relation is `affiliated_with`, not `same_as`.


## Phase 3 decisions (Jason, 5 Dec 2026, ET)

1. ICFS: approved robots override (Jason, 2026-12-05) — slow logged UI-equivalent crawl only; no crafted widget queries, Table API, or login. Policy default remains respect; overrides are explicit.
2. ELS / ECFS filer PDFs: re-test from the VM; if still 403, gap report, no evasion. Filer uploads are access-pending; docs.fcc.gov is in scope.
3. ECFS key from secret/env; DEMO_KEY only in mock smoke tests.
4. History: production onboarding is `full_history` for every source, with full-text attachments. A recent list is not the scope. What cannot be reached is a coverage gap.
5. OCR (tesseract/ocrmypdf) in the VM/container image now.
6. Affiliates stay separate, linked by affiliated_with, never merged.
Scope: ELS parked, excluded from the mock / Phase 4 slice. Mock pilot = ULS microwave, ECFS 23-320, ICFS SAT.
