# Extract text

When to use it: a file is already in the object store, or a chunk has no page locator.

## Inputs

A stored `doc.document` id, or a `registry.source` `source_key` such as `fcc.ecfs`.

## Steps

1. `regintel extract run --document <uuid>` re-reads the stored bytes. A PDF uses native text. A docx, rtf, or txt uses `extract/office.py`. A legacy `.doc` uses LibreOffice when `soffice` is on `PATH`. Check: the command prints `chars` greater than 0, and every chunk has `loc_ordinal = 1`.
2. `regintel extract ocr --scope <source_key>` OCRs PDFs whose active text is empty. `--only-low-text` also takes text at or below `--max-chars` (default 80). `--scope` matches `source_key`, `registry.integration.scope_key`, or `workflow.harvest_item.scope_key`, so `icfs.sat` selects that crawl. Each document is committed, and a row already `method = ocr` is skipped, so a stopped run resumes. `--per-minute` (default 30) pauses between documents. `--limit` stops after that many. It uses `pdftoppm` and `tesseract`, and the chunks keep Tesseract word boxes as page locators. If either binary is missing, those rows are skipped and counted, not failed.

```bash
regintel extract ocr --scope icfs.sat --only-low-text --limit 20 --per-minute 30
regintel extract ocr --scope icfs.sat --only-low-text --per-minute 30
```

Time a `--limit 20` run and scale. About 11,714 exhibits were nearly empty. A few seconds per page is many hours. Do not start the full run until that probe looks right.
3. `regintel extract backfill-locators --scope <source_key>` writes a locator for every active chunk that has none. `--dry-run` counts them and does not write. Run it again: `written` is 0.

## Done

Every stored chunk has a page locator. PDF locators are in PDF points. Office files use page 1 and a zero-area box, because they have no page geometry.

## Stop conditions

Do not send a file to the vision fallback from these commands. Vision spends money and stays behind `document_vision_fallback`. If OCR tools are absent, record that the text is still empty and install the tools. Do not invent a second OCR script.

## Lessons

- **2026-12-07.** `ocrmypdf` was missing on the worker, so OCR never ran. Tesseract is the one OCR path. Word boxes are converted into the same point space native PDF text uses.
