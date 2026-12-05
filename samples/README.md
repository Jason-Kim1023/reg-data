# Phase 3 samples (fetched Sat 5 Dec 2026, ET). Each file has a sibling .meta.json/.tsv with URL + timestamp.
- uls/: first 200 lines of HD/EN/LO/AN/FR/PA/EM from complete/l_micro.zip (meta in l_micro.meta.json), counts file, earlier daily l_mw_fri/l_mi_fri extracts.
- ecfs/: proceedings_23-320.json, filings_23-320_nonexpress_p1.json, filings_23-320_orders.json (filter ignored by API), filings_q_Astranis.json, 3 docs.fcc.gov PDFs (documents.meta.tsv).
- icfs/: home + SAT-LOA-20261119-00459 network captures (one page view each), 2 exhibits (attachments.meta.json).
- els/: RSS NewGrants read via WebFetch (box gets 403).
- extract_probe_results.json: per-document native-text stats (script: ../extract_probe.py).
Full ULS weekly zip lives in ../cache (rebuildable, not a sample).
