"""Phase 3 extraction probe: native text quality per page (no OCR engine installed on the box)."""
import sys, re, json, pymupdf, pdfplumber
def page_stats(page):
    text = page.get_text("text")
    chars = len(text.strip())
    words = re.findall(r"[A-Za-z]{2,}", text)
    tokens = text.split()
    garbled = 0 if not tokens else sum(1 for t in tokens if not re.search(r"[A-Za-z0-9]", t) or re.search(r"[\ufffd]", t)) / len(tokens)
    area = page.rect.width * page.rect.height
    img_area = 0.0
    for info in page.get_image_info():
        x0,y0,x1,y1 = info["bbox"]; img_area += max(0,(x1-x0))*max(0,(y1-y0))
    blocks = [b for b in page.get_text("blocks") if b[4].strip()]
    # crude multi-column signal: text blocks whose x0 sits right of page middle while others sit left on same band
    mid = page.rect.width/2
    left = sum(1 for b in blocks if b[2] < mid+10); right = sum(1 for b in blocks if b[0] > mid-10)
    return dict(chars=chars, words=len(words), garbled_ratio=round(garbled,3), image_ratio=round(min(1,img_area/area),3), two_col_hint= left>3 and right>3)
out = {}
for path in sys.argv[1:]:
    doc = pymupdf.open(path)
    pages = [page_stats(p) for p in doc]
    n = len(pages)
    low = [i+1 for i,p in enumerate(pages) if p["chars"] < 200]
    scanned = [i+1 for i,p in enumerate(pages) if p["chars"] < 50 and p["image_ratio"] > 0.5]
    tables = 0
    with pdfplumber.open(path) as pl:
        for pg in pl.pages[:min(n, 40)]:
            tables += len(pg.find_tables())
    md_sample = doc[0].get_text("text")[:300].replace("\n"," ")
    out[path] = dict(pages=n, total_chars=sum(p["chars"] for p in pages), low_text_pages=low[:20], low_text_count=len(low),
                     scanned_like=scanned[:20], mean_garbled=round(sum(p["garbled_ratio"] for p in pages)/n,3),
                     max_image_ratio=max(p["image_ratio"] for p in pages), two_col_pages=sum(p["two_col_hint"] for p in pages),
                     tables_in_first_40_pages=tables, producer=doc.metadata.get("producer"), creator=doc.metadata.get("creator"), first_page=md_sample)
print(json.dumps(out, indent=1))
