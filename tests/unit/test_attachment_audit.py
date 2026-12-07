"""Scorer for attachment text versus the filing it was linked to."""

from regintel.validation.audit import score_attachment
from regintel.validation.report import evaluate_done


def test_filing_ref_in_the_text_is_ok():
    scored = score_attachment(
        text="Comment of SpaceX on filing 111 about the docket.",
        filing_ref="111",
        filer_names=["Space Exploration Technologies Corp."],
    )
    assert scored["verdict"] == "ok"
    assert "filing_ref" in scored["evidence"]


def test_a_different_filing_mention_is_suspicious():
    scored = score_attachment(
        text="Exhibit for filing 999 by Globex, with a long enough body to score.",
        filing_ref="111",
        filename="spacex-comment.pdf",
    )
    assert scored["verdict"] == "suspicious"
    assert any(item.startswith("other_filing:999") for item in scored["evidence"])


def test_a_right_title_does_not_excuse_another_filing_in_the_body():
    scored = score_attachment(
        text="Exhibit for filing 999 by Globex, with a long enough body to score.",
        title="111",
        filing_ref="111",
    )
    assert scored["verdict"] == "suspicious"


def test_no_overlap_is_weak_not_suspicious():
    scored = score_attachment(
        text="Dear Commission, I agree with the proposal as it was written.",
        filing_ref="111",
        filer_names=["SpaceX"],
    )
    assert scored["verdict"] == "weak"


def test_done_checklist_requires_the_source_total():
    missing = evaluate_done(
        loaded=2,
        reported=None,
        attachments={"total": 1, "downloaded": 1, "extracted": 1, "ocr": 0, "gaps": 0},
        gaps=[],
        has_coverage=True,
        completion_rows=0,
        parked=0,
    )
    assert missing["items"]["records"]["pass"] is False
    ready = evaluate_done(
        loaded=2,
        reported=2,
        attachments={"total": 1, "downloaded": 1, "extracted": 1, "ocr": 0, "gaps": 0},
        gaps=[{"what": "https://example.test/a", "why": "captcha"}],
        has_coverage=True,
        completion_rows=0,
        parked=0,
    )
    assert ready["ok"] is True
    assert ready["items"]["suspicious_attachments"]["pass"] is True
    assert ready["items"]["locators"]["pass"] is True
    blocked = evaluate_done(
        loaded=2,
        reported=2,
        attachments={"total": 1, "downloaded": 1, "extracted": 1, "ocr": 0, "gaps": 0},
        gaps=[],
        has_coverage=True,
        completion_rows=0,
        parked=0,
        suspicious=1,
        chunks=2,
        chunks_with_locators=1,
    )
    assert blocked["items"]["suspicious_attachments"]["pass"] is False
    assert blocked["items"]["locators"]["pass"] is False
    assert blocked["ok"] is False
