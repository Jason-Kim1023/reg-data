# Extract text

When to use it: a file is already in the object store, or a chunk has no page locator.

## Inputs

A stored `doc.document` id, or a `registry.source` `source_key` such as `fcc.ecfs`.

## Steps

1. `regintel extract run --document <uuid>` re-reads the stored bytes. A PDF uses native text. A docx, rtf, or txt uses `extract/office.py`. A legacy `.doc` uses LibreOffice when `soffice` is on `PATH`. Check: the command prints `chars` greater than 0, and every chunk has `loc_ordinal = 1`.
2. `regintel extract ocr --scope <source_key>` OCRs PDFs whose active text is empty. It uses `pdftoppm` and `tesseract`. If either binary is missing, those rows are skipped and counted, not failed. A second run does not add another active text row.
3. `regintel extract backfill-locators --scope <source_key>` writes a locator for every active chunk that has none. `--dry-run` counts them and does not write. Run it again: `written` is 0.

## Done

Every stored chunk has a page locator. PDF locators are in PDF points. Office files use page 1 and a zero-area box, because they have no page geometry.

## Stop conditions

Do not send a file to the vision fallback from these commands. Vision spends money and stays behind `document_vision_fallback`. If OCR tools are absent, record that the text is still empty and install the tools. Do not invent a second OCR script.

## Lessons

- **2026-12-07.** `ocrmypdf` was missing on the worker, so OCR never ran. Tesseract is the one OCR path. Word boxes are converted into the same point space native PDF text uses.
