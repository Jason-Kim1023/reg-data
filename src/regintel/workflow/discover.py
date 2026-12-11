"""`regintel source discover`. One workflow run, one SourceDiscoverySpec per source.

No new table. Seeds from the orchestrator stay leads until this run fetches them.
A block is an access observation and a coverage gap. The engine does not open
a desktop browser.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.contracts.artifacts import (
    AccessMethod,
    Basis,
    Claim,
    DocRef,
    EvidenceRef,
    ObservedBarrier,
    SourceDiscoverySpec,
)
from regintel.db import all_, exec_, first
from regintel.fetch.guard import host_of
from regintel.fetch.sample import TEMPLATES, infer_template, record_unfetched, take_sample
from regintel.fetch.store import ObjectStore, read_storage_uri
from regintel.runtime.ingest_shared import write_coverage
from regintel.runtime.platform import put_artifact
from regintel.workflow.engine import (
    audit,
    checkpoint_row,
    create_request,
    create_run,
    enqueue_step,
    ensure_checkpoint,
    save_checkpoint,
    set_run,
)
from regintel.workflow.reasons import (
    apply_award_match,
    archive_fetch_order,
    awards_from_index,
    drop_sentences,
    is_html,
    is_spectrum_awards_index,
    isolate_main,
    map_award_pages,
    match_for_page,
    matching_fetch,
    reason_for_award,
    repeated_sentences,
    same_url,
    url_key,
    verify_span,
)

SOURCE_KEY = re.compile(r"^[a-z0-9]+(\.[a-z0-9_]+)+$")
JURISDICTION = re.compile(r"^[A-Z0-9-]{2,16}$")
KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ROLES = ("index", "home", "portal", "api_docs", "other", "index_item")
PRIMARY_ROLES = ("index", "home", "portal", "api_docs")
HOST_DELAY_S = 2.0
HOST_CHALLENGE = frozenset({"captcha", "waf_block"})
ROLE_RANK = {role: index for index, role in enumerate(ROLES)}
SOURCE_TYPES = ("licensing_db", "filing_system", "docket_system", "registry", "gazette", "other")
ACCESS_KIND = {
    "tabular_file": "bulk_file",
    "rest_paged": "rest_api",
    "bulk_file": "bulk_file",
    "custom_plugin": "browser_portal",
    "html_table": "html_search",
}


@dataclass(frozen=True)
class Seed:
    url: str
    basis: str
    role: str
    label: str
    source_key: str
    template: str | None
    source_type: str
    name: str
    key_env: str | None = None

    def as_dict(self) -> dict[str, Any]:
        body = {
            "basis": self.basis,
            "label": self.label,
            "name": self.name,
            "role": self.role,
            "source_key": self.source_key,
            "source_type": self.source_type,
            "template": self.template,
            "url": self.url,
        }
        if self.key_env:
            body["key_env"] = self.key_env
        return body


@dataclass(frozen=True)
class DiscoverRequest:
    jurisdiction_code: str
    jurisdiction_name: str
    authority_name: str
    authority_short: str | None
    queries: tuple[str, ...]
    seeds: tuple[Seed, ...]
    max_sources: int

    def to_json(self) -> dict[str, Any]:
        return {
            "authority_name": self.authority_name,
            "authority_short": self.authority_short,
            "jurisdiction_code": self.jurisdiction_code,
            "jurisdiction_name": self.jurisdiction_name,
            "max_sources": self.max_sources,
            "queries": list(self.queries),
            "seeds": [seed.as_dict() for seed in self.seeds],
        }


def _key_env_name(value: Any) -> str | None:
    """Environment variable name only. The value is read at fetch time and is not stored."""
    if value in (None, ""):
        return None
    name = str(value).strip()
    if not KEY_ENV.match(name):
        raise ValueError("key_env must be an environment variable name")
    return name


def _obj(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, str):
        return json.loads(value)
    return dict(value)


def parse_request(raw: dict, *, max_sources: int | None = None) -> DiscoverRequest:
    """Normalize orchestrator input. Raises ValueError on a contract miss."""
    cap = max_sources if max_sources is not None else int(raw.get("max_sources") or 25)
    if cap < 1:
        raise ValueError("max_sources must be at least 1")
    code = str(raw.get("jurisdiction_code") or "").strip().upper()
    if not JURISDICTION.match(code):
        raise ValueError("jurisdiction_code must be an ISO-like code")
    name = str(raw.get("jurisdiction_name") or "").strip()
    authority = str(raw.get("authority_name") or "").strip()
    if not name or not authority:
        raise ValueError("jurisdiction_name and authority_name are required")
    short = raw.get("authority_short")
    short_name = str(short).strip() if short else None
    queries = tuple(str(item).strip() for item in (raw.get("queries") or []) if str(item).strip())
    seeds: list[Seed] = []
    for item in raw.get("seeds") or []:
        if not isinstance(item, dict):
            raise ValueError("each seed must be an object")
        url = str(item.get("url") or "").strip()
        if not url.startswith(("https://", "http://")):
            raise ValueError(f"seed url must be http(s): {url}")
        basis = str(item.get("basis") or "inferred")
        if basis not in {"inferred", "documented"}:
            raise ValueError("seed basis must be inferred or documented")
        role = str(item.get("role") or "other")
        if role not in ROLES:
            raise ValueError(f"unknown seed role {role}")
        source_key = str(item.get("source_key") or "").strip()
        if not SOURCE_KEY.match(source_key):
            raise ValueError(f"source_key must look like fcc.auction: {source_key}")
        source_type = str(item.get("source_type") or "other")
        if source_type not in SOURCE_TYPES:
            raise ValueError(f"unknown source_type {source_type}")
        template = item.get("template")
        template_name = str(template) if template else None
        label = str(item.get("label") or url).strip()
        source_name = str(item.get("name") or label or source_key).strip()
        key_env = _key_env_name(item.get("key_env"))
        seeds.append(
            Seed(
                url=url,
                basis=basis,
                role=role,
                label=label,
                source_key=source_key,
                template=template_name,
                source_type=source_type,
                name=source_name,
                key_env=key_env,
            )
        )
    if not seeds:
        raise ValueError("at least one seed is required")
    ordered = tuple(sorted(seeds, key=lambda seed: (ROLE_RANK[seed.role], seed.url, seed.source_key)))
    return DiscoverRequest(
        jurisdiction_code=code,
        jurisdiction_name=name,
        authority_name=authority,
        authority_short=short_name,
        queries=queries,
        seeds=ordered,
        max_sources=cap,
    )


def _idempotency(target: str, request: DiscoverRequest) -> str:
    raw = json.dumps({"request": request.to_json(), "target": target}, sort_keys=True, separators=(",", ":"))
    return "discover:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ensure_registry(session: Session, request: DiscoverRequest) -> dict[str, UUID]:
    exec_(
        session,
        """
        INSERT INTO registry.jurisdiction (jurisdiction_code, name, data_protection_regime)
        VALUES (:code, :name, 'unknown')
        ON CONFLICT (jurisdiction_code) DO NOTHING
        """,
        code=request.jurisdiction_code,
        name=request.jurisdiction_name,
    )
    found = first(
        session,
        """
        SELECT authority_id FROM registry.authority
         WHERE jurisdiction_code = :code AND name = :name
        """,
        code=request.jurisdiction_code,
        name=request.authority_name,
    )
    if found:
        authority_id = found["authority_id"]
    else:
        authority_id = uuid4()
        exec_(
            session,
            """
            INSERT INTO registry.authority (authority_id, jurisdiction_code, name, short_name)
            VALUES (:id, :code, :name, :short)
            """,
            id=authority_id,
            code=request.jurisdiction_code,
            name=request.authority_name,
            short=request.authority_short,
        )
    sources: dict[str, UUID] = {}
    for seed in request.seeds:
        if seed.source_key in sources:
            continue
        row = first(
            session,
            "SELECT source_id FROM registry.source WHERE source_key = :key",
            key=seed.source_key,
        )
        if row:
            sources[seed.source_key] = row["source_id"]
            continue
        source_id = uuid4()
        exec_(
            session,
            """
            INSERT INTO registry.source (
                source_id, source_key, authority_id, name, source_type, lifecycle_state
            ) VALUES (
                :id, :key, :authority, :name, :stype, 'proposed'
            )
            """,
            id=source_id,
            key=seed.source_key,
            authority=authority_id,
            name=seed.name,
            stype=seed.source_type,
        )
        sources[seed.source_key] = source_id
    return sources


def prepare_discover(
    session: Session,
    target: str,
    raw: dict,
    *,
    operator: str,
    max_sources: int = 25,
) -> dict[str, Any]:
    """Open the discover run and a ready job. Does not fetch."""
    request = parse_request(raw, max_sources=max_sources)
    sources = _ensure_registry(session, request)
    primary = sources[request.seeds[0].source_key]
    idem = _idempotency(target, request)
    request_id = create_request(
        session,
        target_ref=target,
        idempotency_key=idem,
        history_mode="reachable_plus_gap_report",
        requested_by=operator,
        target_kind="authority",
    )
    run_id = create_run(
        session,
        request_id=request_id,
        source_id=primary,
        scope_key=target,
        idempotency_key=idem,
        workflow_type="discover",
        state="ACCEPTED",
    )
    body = request.to_json()
    exec_(
        session,
        """
        UPDATE workflow.workflow_run
           SET input = CAST(:inp AS jsonb),
               context = CAST(:ctx AS jsonb)
         WHERE run_id = :id
        """,
        inp=json.dumps(body),
        ctx=json.dumps({"source_ids": {key: str(value) for key, value in sources.items()}}),
        id=run_id,
    )
    ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=primary,
        scope_key=target,
        mode="reachable_plus_gap_report",
        sample_limit=request.max_sources,
    )
    enqueue_step(
        session,
        run_id=run_id,
        step_name="discover",
        queue="onboard",
        idempotency_key=f"{run_id}:discover",
        agent="discovery",
        payload={"target": target},
    )
    kept, overflow = _split(request)
    return {
        "ok": True,
        "run_id": str(run_id),
        "workflow_type": "discover",
        "fetch": [seed.url for seed in kept],
        "overflow": [seed.url for seed in overflow],
        "queries": list(request.queries),
    }


def _split(request: DiscoverRequest) -> tuple[tuple[Seed, ...], tuple[Seed, ...]]:
    kept = request.seeds[: request.max_sources]
    overflow = request.seeds[request.max_sources :]
    return kept, overflow


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def assert_phase1_payload(session: Session, payload: dict) -> None:
    """Observed claims cite a stored object. verified is not a basis."""
    for claim in payload.get("known_limitations") or []:
        basis = claim.get("basis")
        if basis == "verified":
            raise ValueError("verified is not a discovery basis")
        if basis not in {"documented", "observed", "inferred"}:
            raise ValueError(f"unknown basis {basis}")
        if basis != "observed":
            continue
        evidence = claim.get("evidence") or []
        if not evidence:
            raise ValueError("observed claim has no evidence")
        for item in evidence:
            sha = item.get("object_sha256")
            row = first(session, "SELECT media_type FROM raw.raw_object WHERE sha256 = :sha", sha=sha)
            if row is None:
                raise ValueError(f"observed sha {sha} is not in raw.raw_object")


def _load_fetches(session: Session, source_id: UUID) -> list[dict]:
    return [
        dict(row)
        for row in all_(
            session,
            """
            SELECT f.url, f.http_status, f.sha256, f.fetched_at, o.media_type, o.storage_uri
              FROM raw.fetch f
              LEFT JOIN raw.raw_object o ON o.sha256 = f.sha256
             WHERE f.source_id = :source AND f.sha256 IS NOT NULL
             ORDER BY f.url, f.fetched_at
            """,
            source=source_id,
        )
    ]


def _load_observations(session: Session, source_id: UUID) -> list[dict]:
    return [
        dict(row)
        for row in all_(
            session,
            """
            SELECT url, outcome, http_status, observed_at, note
              FROM registry.access_observation
             WHERE source_id = :source
             ORDER BY url, observed_at
            """,
            source=source_id,
        )
    ]


DESKTOP_FINDINGS = frozenset({"captcha", "login_required", "waf_block"})
TEMPLATE_RANK = ("tabular_file", "rest_paged", "bulk_file", "custom_plugin", "html_table")


def _note_value(note: str | None, key: str) -> str | None:
    for part in str(note or "").split(";"):
        part = part.strip()
        if part.startswith(f"{key}="):
            value = part.split("=", 1)[1].strip()
            return value or None
    return None


def _finding(row: dict) -> str:
    named = _note_value(row.get("note"), "finding")
    if named:
        return named
    return str(row.get("outcome") or "unfetched")


def _latest_observation(observations: list[dict], url: str) -> dict | None:
    rows = [row for row in observations if row["url"] == url]
    browser = [row for row in rows if _note_value(row.get("note"), "mode") == "browser"]
    pool = browser or rows
    return pool[-1] if pool else None


def _gap_why(row: dict | None) -> str:
    if row is None:
        return "unfetched"
    finding = _finding(row)
    if finding in DESKTOP_FINDINGS and _note_value(row.get("note"), "mode") == "browser":
        return "needs_desktop_browser"
    return finding


def _primary_urls(seeds: tuple[Seed, ...]) -> set[str]:
    primary = {seed.url for seed in seeds if seed.role in PRIMARY_ROLES}
    return primary or {seed.url for seed in seeds}


def _site(host: str) -> str:
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        return host[4:]
    return host


def _owned_page(url: str, sites: set[str]) -> bool:
    site = _site(host_of(url))
    return any(site == own or site.endswith("." + own) for own in sites)


def source_sites(seeds: tuple[Seed, ...]) -> set[str]:
    """Hosts of the primary seeds. Third-party pages are not in this set."""
    sites = {_site(host_of(seed.url)) for seed in seeds if seed.role in PRIMARY_ROLES}
    return sites or {_site(host_of(seed.url)) for seed in seeds}


def template_medias(fetches: list[dict], seeds: tuple[Seed, ...]) -> list[str]:
    """Media types of fetched pages on the source's own hosts."""
    sites = source_sites(seeds)
    return [
        str(row.get("media_type") or "")
        for row in fetches
        if row.get("url") and _owned_page(str(row["url"]), sites)
    ]


def _result_finding(note: str | None, reason: str | None) -> str:
    for part in str(note or "").split(";"):
        part = part.strip()
        if part.startswith("finding="):
            return part.split("=", 1)[1].strip() or "unfetched"
    return reason or "unfetched"


def choose_template(medias: list[str], hint: str | None) -> tuple[str | None, str | None]:
    """Prefer a data file over the first HTML page. The guess stays inferred."""
    guesses: list[str] = []
    for media in medias:
        guessed, _disagreed = infer_template(media or "", b"", None)
        if guessed and guessed not in guesses:
            guesses.append(guessed)
    chosen = next((name for name in TEMPLATE_RANK if name in guesses), None)
    clean = hint if hint in TEMPLATES else None
    if chosen and clean and chosen != clean:
        return chosen, clean
    return chosen or clean, None


def discover_reason(status: str | None, state: str | None) -> str | None:
    """`needs_desktop_browser` only when the run stopped on the last automated rung."""
    if status == "completed":
        return None
    if state == "BLOCKED_NEEDS_HUMAN":
        return "needs_desktop_browser"
    if status == "failed":
        return "failed"
    return status or "incomplete"


def _award_links(session: Session, source_id, index_url: str) -> list[str]:
    """Award URLs parsed from a stored spectrum index. The index URL itself is not one of them."""
    fetches = _load_fetches(session, source_id)
    bodies = _bodies(fetches)
    body = None
    for row in fetches:
        if same_url(str(row["url"]), index_url):
            body = bodies.get(str(row["url"]))
            break
    if not body:
        return []
    return [award["url"] for award in awards_from_index(body, index_url)]


def _bodies(fetches: list[dict]) -> dict[str, bytes]:
    bodies: dict[str, bytes] = {}
    for row in fetches:
        uri = row.get("storage_uri")
        if not uri or row["url"] in bodies:
            continue
        body = read_storage_uri(str(uri))
        if body:
            bodies[row["url"]] = body
    return bodies


def _recon_row(recon: list[dict], url: str) -> dict | None:
    for item in recon:
        if item.get("disposition") == "fetched" and same_url(str(item.get("url") or ""), url):
            return item
    return None


def _attach_award_reasons(
    session: Session,
    *,
    seeds: tuple[Seed, ...],
    by_url: dict[str, dict],
    recon: list[dict],
    gaps: list[dict],
    claims: list[Claim],
    agent,
    run_id: str | None = None,
) -> None:
    """One reason per award listed on a spectrum awards index. The index row stays empty."""
    index_url = next(
        (
            seed.url
            for seed in seeds
            if seed.role == "index" and seed.url in by_url and is_spectrum_awards_index(seed.url)
        ),
        None,
    )
    if index_url is None:
        index_url = next((url for url in by_url if is_spectrum_awards_index(url)), None)
    if index_url is None:
        return
    bodies = _bodies(list(by_url.values()))
    index_body = bodies.get(index_url)
    if not index_body:
        return
    awards = awards_from_index(index_body, index_url)
    host_pages: list[tuple[str, str]] = []
    isolated: dict[str, str] = {}
    for url, row in by_url.items():
        raw = bodies.get(url)
        if not raw or not is_html(raw, row.get("media_type")):
            continue
        text = isolate_main(raw, row.get("media_type"))
        isolated[url] = text
        host_pages.append((_site(host_of(url)), text))
    banned = repeated_sentences(host_pages)
    seed_rows = [
        {"url": seed.url, "label": seed.label, "name": seed.name, "role": seed.role} for seed in seeds
    ]
    uncertain: list[dict] = []
    mapped = map_award_pages(
        awards, list(by_url.values()), bodies, seeds=seed_rows, uncertain=uncertain
    )
    ambiguous: list[dict] = []
    match_pending = False
    for item in uncertain:
        question = {
            "url": item["url"],
            "title": item["title"],
            "url_leaf": item["url_leaf"],
            "main_text": item["main_text"],
            "rows": item["rows"],
        }
        answer = match_for_page(question, session=session, agent=agent, run_id=run_id)
        if answer.get("row_ids") or answer.get("none") is True:
            apply_award_match(mapped, item, answer)
            continue
        if answer.get("detail") == "agent_null":
            ambiguous.append(item)
            continue
        match_pending = True
    if match_pending:
        for award in mapped:
            pages = [
                page
                for page in award["pages"]
                if not same_url(str(page["url"]), index_url) and page.get("url") in bodies
            ]
            if pages:
                _ensure_award_recon(recon, award, pages[0])
                continue
            what = award["url"] or award["name"]
            gaps.append(
                {
                    "host": host_of(what) if str(what).startswith(("http://", "https://")) else host_of(index_url),
                    "http_status": None,
                    "what": what,
                    "why": "award_page_missing",
                    "detail": "pending_match",
                }
            )
        _record_match_gaps(gaps, ambiguous)
        _clear_index_reasons(recon)
        return
    for award in mapped:
        attached = list(award["pages"])
        pages = [
            page
            for page in attached
            if not same_url(str(page["url"]), index_url) and page.get("url") in bodies
        ]
        if pages:
            _ensure_award_recon(recon, award, pages[0])
        if not attached:
            what = award["url"] or award["name"]
            gaps.append(
                {
                    "host": host_of(what) if str(what).startswith(("http://", "https://")) else host_of(index_url),
                    "http_status": None,
                    "what": what,
                    "why": "award_page_missing",
                }
            )
            continue
        if not pages:
            continue
        chunks: list[str] = []
        prepared: list[tuple[dict, str]] = []
        for page in pages:
            raw = bodies[str(page["url"])]
            media = page.get("media_type")
            if is_html(raw, media):
                host_ban = banned.get(_site(host_of(str(page["url"]))), set())
                text = drop_sentences(isolated.get(str(page["url"]), ""), host_ban)
            else:
                text = isolate_main(raw, media)
            prepared.append((page, text))
            if text:
                chunks.append(text)
        combined = "\n\n".join(chunks)
        found = (
            reason_for_award(combined, award["name"], session=session, agent=agent, run_id=run_id)
            if combined
            else {"detail": "not_reached"}
        )
        target = _recon_row(recon, award["url"])
        if target is None or target.get("role") == "index":
            target = next(
                (
                    row
                    for page, _text in prepared
                    if (row := _recon_row(recon, str(page["url"]))) is not None and row.get("role") != "index"
                ),
                None,
            )
        if not found.get("why"):
            what = award["url"] if target is None else str(target["url"])
            detail = str(found.get("detail") or "not_reached")
            gaps.append(
                {
                    "host": host_of(what),
                    "http_status": 200,
                    "what": what,
                    "why": "reason_not_found",
                    "detail": detail,
                }
            )
            if target is not None:
                target["award"] = award["name"]
                if award.get("index_unlisted"):
                    target["index_unlisted"] = True
            continue
        holder = next(
            (page for page, text in prepared if verify_span(found["span"], text)),
            pages[0],
        )
        row = _recon_row(recon, str(holder["url"]))
        if row is None or row.get("role") == "index":
            row = target
        if row is None:
            continue
        row["award"] = award["name"]
        if award.get("index_unlisted"):
            row["index_unlisted"] = True
        row["why"] = found["why"]
        row["label"] = found["label"]
        row["evidence_span"] = found["span"]
        row["reason_basis"] = found["basis"]
        when = _as_utc(holder["fetched_at"])
        claims.append(
            Claim(
                statement=f"{found['why']}: {found['span']}"[:500],
                basis=Basis.documented if found["basis"] == "documented" else Basis.inferred,
                confidence=0.8 if found["basis"] == "documented" else 0.55,
                evidence=(
                    EvidenceRef(
                        kind="document_span",
                        object_sha256=str(holder["sha256"]),
                        locator={"span": found["span"], "url": str(holder["url"])},
                        url=str(holder["url"]),
                        retrieved_at=when,
                    ),
                ),
            )
        )
    _record_match_gaps(gaps, ambiguous)
    _clear_index_reasons(recon)


def _match_candidates(item: dict) -> list[dict]:
    rows = [row for row in item.get("rows") or [] if isinstance(row, dict)]
    marked = [row for row in rows if row.get("candidate")]
    if not marked and rows:
        best = max(float(row.get("score") or 0) for row in rows)
        marked = [row for row in rows if float(row.get("score") or 0) == best]
    return [
        {
            "id": row.get("id"),
            "title": row.get("title"),
            "link": row.get("link"),
            "score": row.get("score"),
        }
        for row in marked
    ]


def _record_match_gaps(gaps: list[dict], ambiguous: list[dict]) -> None:
    for item in ambiguous:
        gaps.append(
            {
                "host": host_of(str(item["url"])),
                "http_status": None,
                "what": item["url"],
                "why": "ambiguous_award_match",
                "detail": str(item.get("title") or ""),
                "title": str(item.get("title") or ""),
                "candidates": _match_candidates(item),
            }
        )


def _clear_index_reasons(recon: list[dict]) -> None:
    for item in recon:
        if item.get("role") == "index" or is_spectrum_awards_index(str(item.get("url") or "")):
            item["why"] = None
            item["evidence_span"] = None
            item["reason_basis"] = None


def _ensure_award_recon(recon: list[dict], award: dict, page: dict) -> dict:
    """One reconciliation row per named award, including a page shared by several rows."""
    row = _recon_row(recon, str(award["url"]))
    if row is not None and row.get("role") != "index":
        if page.get("sha256") and not row.get("raw_object"):
            row["raw_object"] = page.get("sha256")
        row["page_url"] = str(page["url"])
        return row
    row = {
        "disposition": "fetched",
        "role": "index_item",
        "url": str(award["url"]),
        "why": None,
        "evidence_span": None,
        "raw_object": page.get("sha256"),
        "page_url": str(page["url"]),
        "reason_basis": None,
    }
    recon.append(row)
    return row


def _artifact_for(
    session: Session,
    *,
    request: DiscoverRequest,
    seeds: tuple[Seed, ...],
    fetches: list[dict],
    observations: list[dict],
    overflow: tuple[Seed, ...],
    agent=None,
    run_id: str | None = None,
) -> tuple[dict, list[dict], str, float]:
    by_url = {}
    for row in fetches:
        by_url.setdefault(row["url"], row)
    seed_by_url = {seed.url: seed for seed in seeds}
    claims: list[Claim] = []
    docs: list[DocRef] = []
    questions: list[str] = []
    recon: list[dict] = []
    gaps: list[dict] = []
    primary = _primary_urls(seeds)
    fetched_sites = {_site(host_of(str(url))) for url in by_url}
    source_blocked = False
    for seed in seeds:
        if seed in overflow or seed.url in {item.url for item in overflow}:
            gaps.append(
                {
                    "host": host_of(seed.url),
                    "http_status": None,
                    "what": seed.url,
                    "why": "past_max_sources",
                }
            )
            recon.append(
                {
                    "disposition": "past_max_sources",
                    "role": seed.role,
                    "url": seed.url,
                    "why": "past_max_sources",
                }
            )
            questions.append(f"past_max_sources {seed.url}")
            claims.append(
                Claim(
                    statement=f"Unfetched lead {seed.url}",
                    basis=Basis.inferred,
                    confidence=0.2,
                )
            )
            continue
        fetched = by_url.get(seed.url)
        if not (fetched and fetched.get("sha256")):
            fetched = next(
                (
                    row
                    for row in by_url.values()
                    if row.get("sha256") and same_url(str(row["url"]), seed.url)
                ),
                None,
            )
        archive = None if fetched and fetched.get("sha256") else matching_fetch(seed.url, list(by_url.values()))
        if archive and archive.get("sha256") and not same_url(str(archive["url"]), seed.url):
            when = _as_utc(archive["fetched_at"])
            archive_url = str(archive["url"])
            fetched_statement = f"Fetched {archive_url}"
            if not any(claim.statement == fetched_statement for claim in claims):
                claims.append(
                    Claim(
                        statement=fetched_statement,
                        basis=Basis.observed,
                        confidence=1.0,
                        evidence=(
                            EvidenceRef(
                                kind="raw_object",
                                object_sha256=str(archive["sha256"]),
                                locator={
                                    "http_status": int(archive["http_status"]),
                                    "media_type": archive.get("media_type"),
                                    "url": archive_url,
                                    "obtained_via": "archive_copy",
                                },
                                url=archive_url,
                                retrieved_at=when,
                            ),
                        ),
                    )
                )
            claims.append(
                Claim(
                    statement=f"archive copy of {seed.url}",
                    basis=Basis.inferred,
                    confidence=0.6,
                )
            )
            recon.append(
                {
                    "disposition": "fetched",
                    "role": seed.role,
                    "url": seed.url,
                    "why": None,
                    "evidence_span": None,
                    "raw_object": archive.get("sha256"),
                    "archive_url": str(archive["url"]),
                    "obtained_via": "archive_copy",
                    "reason_basis": None,
                }
            )
            blocked = _latest_observation(observations, seed.url)
            why = _gap_why(blocked)
            if (
                why == "needs_desktop_browser"
                and seed.url in primary
                and _site(host_of(seed.url)) not in fetched_sites
            ):
                source_blocked = True
            if blocked is not None:
                gaps.append(
                    {
                        "host": host_of(seed.url),
                        "http_status": blocked.get("http_status"),
                        "note": blocked.get("note"),
                        "what": seed.url,
                        "why": why,
                    }
                )
            continue
        if fetched and fetched.get("sha256"):
            when = _as_utc(fetched["fetched_at"])
            evidence = (
                EvidenceRef(
                    kind="raw_object",
                    object_sha256=fetched["sha256"],
                    locator={
                        "http_status": int(fetched["http_status"]),
                        "media_type": fetched.get("media_type"),
                        "url": seed.url,
                    },
                    url=seed.url,
                    retrieved_at=when,
                ),
            )
            claims.append(
                Claim(
                    statement=f"Fetched {seed.url}",
                    basis=Basis.observed,
                    confidence=1.0,
                    evidence=evidence,
                )
            )
            if seed.role == "index":
                claims.append(
                    Claim(
                        statement=f"Index {seed.url} is the authority list",
                        basis=Basis.documented,
                        confidence=1.0,
                        evidence=evidence,
                    )
                )
                docs.append(DocRef(title=seed.label, url=seed.url, kind="other", retrieved_at=when))
            elif seed.role == "api_docs":
                docs.append(DocRef(title=seed.label, url=seed.url, kind="api_docs", retrieved_at=when))
            recon.append(
                {
                    "disposition": "fetched",
                    "role": seed.role,
                    "url": seed.url,
                    "why": None,
                    "evidence_span": None,
                    "raw_object": fetched.get("sha256"),
                    "reason_basis": None,
                }
            )
            continue
        blocked = _latest_observation(observations, seed.url)
        why = _gap_why(blocked)
        if (
            why == "needs_desktop_browser"
            and seed.url in primary
            and _site(host_of(seed.url)) not in fetched_sites
        ):
            source_blocked = True
        gaps.append(
            {
                "host": host_of(seed.url),
                "http_status": None if not blocked else blocked.get("http_status"),
                "note": None if not blocked else blocked.get("note"),
                "what": seed.url,
                "why": why,
            }
        )
        recon.append({"disposition": "gap", "role": seed.role, "url": seed.url, "why": why})
        claims.append(Claim(statement=f"Unfetched lead {seed.url}", basis=Basis.inferred, confidence=0.2))
        if why == "needs_desktop_browser":
            questions.append(f"needs_desktop_browser {seed.url}")
    _attach_award_reasons(
        session,
        seeds=seeds,
        by_url=by_url,
        recon=recon,
        gaps=gaps,
        claims=claims,
        agent=agent,
        run_id=run_id,
    )
    index_fetched = any(seed.role == "index" and seed.url in by_url for seed in seeds)
    any_item = any(seed.role == "index_item" for seed in request.seeds)
    if index_fetched and not any_item:
        index_url = next(seed.url for seed in seeds if seed.role == "index")
        gaps.append(
            {
                "host": host_of(index_url),
                "http_status": 200,
                "what": index_url,
                "why": "index_fetched_without_items",
            }
        )
        questions.append("index_fetched_without_items")
    medias = template_medias(list(by_url.values()), seeds)
    hint = next((seed.template for seed in seeds if seed.template), None)
    template, disagreed = choose_template(medias, hint)
    if disagreed:
        questions.append(f"template hint {disagreed} differs from sample {template}")
    if template:
        claims.append(Claim(statement=f"Template guess is {template}", basis=Basis.inferred, confidence=0.4))
    else:
        claims.append(Claim(statement="No template inferred", basis=Basis.inferred, confidence=0.2))
        questions.append("no template inferred")
    claims_sorted = tuple(sorted(claims, key=lambda claim: (claim.basis.value, claim.statement)))
    observed = any(claim.basis is Basis.observed for claim in claims_sorted)
    confidence = 0.6 if observed else 0.3
    barrier = "none"
    observed_barriers: list[ObservedBarrier] = []
    for row in observations:
        if row["url"] not in primary or not source_blocked:
            continue
        if _note_value(row.get("note"), "mode") != "browser":
            continue
        finding = _finding(row)
        if finding not in DESKTOP_FINDINGS:
            continue
        outcome = finding
        if outcome == "captcha":
            barrier = "captcha"
        elif outcome == "login_required" and barrier != "captcha":
            barrier = "login_required"
        elif barrier == "none":
            barrier = "http_block"
        note = str(row.get("note") or "")
        egress = "other"
        for name in ("box", "webfetch", "vm"):
            if f"network={name}" in note:
                egress = name
                break
        observed_barriers.append(
            ObservedBarrier(
                host=host_of(str(row["url"])),
                status=int(row["http_status"] or 0),
                egress=egress,  # type: ignore[arg-type]
                observed_at=_as_utc(row["observed_at"]),
                note=finding,
            )
        )
    head = seeds[0]
    kind = ACCESS_KIND.get(template or "", "html_search")
    spec = SourceDiscoverySpec(
        source_key=head.source_key,
        name=head.name,
        authority=request.authority_name,
        jurisdiction=request.jurisdiction_code,
        source_type=head.source_type,  # type: ignore[arg-type]
        access_methods=(
            AccessMethod(
                kind=kind,  # type: ignore[arg-type]
                base_url=head.url,
                is_official_feed=False,
            ),
        ),
        documentation=tuple(sorted(docs, key=lambda doc: str(doc.url))),
        formats=tuple(sorted({media for media in medias if media})),
        auth="unknown",
        access_barrier=barrier,  # type: ignore[arg-type]
        robots="unknown",
        observed_barriers=tuple(observed_barriers),
        known_limitations=claims_sorted,
        candidate_scopes=(head.source_key,),
        discovery_confidence=confidence,
    )
    payload = spec.model_dump(mode="json")
    payload["index_reconciliation"] = sorted(recon, key=lambda item: item["url"])
    payload["open_questions"] = sorted(set(questions))
    payload["queries"] = list(request.queries)
    payload["seeds"] = [seed_by_url[seed.url].as_dict() for seed in seeds]
    payload["template_guess"] = {"basis": "inferred", "template": template} if template else None
    lifecycle = (
        "blocked_needs_human"
        if source_blocked
        else ("investigating" if by_url or observations else "proposed")
    )
    return payload, gaps, lifecycle, confidence


def _sources_from_run(session: Session, run_id: UUID) -> dict[str, UUID]:
    run = first(session, "SELECT context FROM workflow.workflow_run WHERE run_id = :id", id=run_id)
    context = _obj(run["context"] if run else {})
    raw_ids = context.get("source_ids") or {}
    return {key: UUID(str(value)) for key, value in raw_ids.items()}


def _open_gate(session: Session, run_id: UUID, reason: str) -> None:
    existing = first(
        session,
        """
        SELECT step_id FROM workflow.workflow_step
         WHERE run_id = :run AND step_name = 'gate:access_block'
        """,
        run=run_id,
    )
    if existing:
        return
    step_id, job_id = enqueue_step(
        session,
        run_id=run_id,
        step_name="gate:access_block",
        queue="onboard",
        idempotency_key=f"{run_id}:gate:access_block",
        agent="discovery",
        payload={"reason": reason},
    )
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'waiting_approval', decision = 'human_required',
               gate_policy_key = 'hard_rules.no_access_bypass', finished_at = now()
         WHERE step_id = :id
        """,
        id=step_id,
    )
    exec_(
        session,
        """
        UPDATE workflow.job
           SET status = 'waiting', last_error = :reason, finished_at = now()
         WHERE job_id = :id
        """,
        id=job_id,
        reason=reason[:2000],
    )


def _close_gate(session: Session, run_id: UUID) -> None:
    """The blocked URLs were fetched or imported, so the access gate is no longer waiting."""
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'succeeded', decision = 'auto', finished_at = now()
         WHERE run_id = :run AND step_name = 'gate:access_block' AND status = 'waiting_approval'
        """,
        run=run_id,
    )
    exec_(
        session,
        """
        UPDATE workflow.job j
           SET status = 'succeeded', finished_at = now()
          FROM workflow.workflow_step s
         WHERE s.step_id = j.step_id
           AND s.run_id = :run
           AND s.step_name = 'gate:access_block'
           AND j.status = 'waiting'
        """,
        run=run_id,
    )


def _save_coverage(
    session: Session,
    *,
    run_id: UUID,
    source_id: UUID,
    scope_key: str,
    summary: dict,
    gaps: list[dict],
) -> None:
    """Write the gap list, replacing the one this run already stored."""
    existing = first(
        session,
        """
        SELECT coverage_report_id FROM quality.coverage_report
         WHERE run_id = :run AND source_id = :source
         ORDER BY generated_at DESC
         LIMIT 1
        """,
        run=run_id,
        source=source_id,
    )
    if existing is None:
        write_coverage(
            session,
            run_id=run_id,
            source_id=source_id,
            scope_key=scope_key,
            history_mode="reachable_plus_gap_report",
            summary=summary,
            gaps=gaps,
        )
        return
    exec_(
        session,
        """
        UPDATE quality.coverage_report
           SET reachable_summary = CAST(:summary AS jsonb),
               gaps = CAST(:gaps AS jsonb),
               generated_at = now()
         WHERE coverage_report_id = :id
        """,
        summary=json.dumps(summary),
        gaps=json.dumps(gaps),
        id=existing["coverage_report_id"],
    )


def execute_discover(
    session: Session,
    run_id: UUID | str,
    *,
    transport,
    store: ObjectStore,
    egress: str,
    operator: str,
    browser=None,
    host_delay_s: float | None = None,
    sleep=time.sleep,
    finish_stored: bool = False,
    agent=None,
) -> dict[str, Any]:
    """Fetch seeds that are not past the cap, write artifacts, and finish the run."""
    run_id = UUID(str(run_id))
    run = first(
        session,
        "SELECT input, scope_key, status, state, source_id FROM workflow.workflow_run WHERE run_id = :id",
        id=run_id,
    )
    if run is None:
        raise ValueError(f"unknown run {run_id}")
    request = parse_request(_obj(run["input"]))
    sources = _ensure_registry(session, request)
    if _sources_from_run(session, run_id) != sources:
        exec_(
            session,
            """
            UPDATE workflow.workflow_run
               SET context = CAST(:ctx AS jsonb)
             WHERE run_id = :id
            """,
            ctx=json.dumps({"source_ids": {key: str(value) for key, value in sources.items()}}),
            id=run_id,
        )
    kept, overflow = _split(request)
    checkpoint_id = ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=sources[request.seeds[0].source_key],
        scope_key=str(run["scope_key"]),
        mode="reachable_plus_gap_report",
        sample_limit=request.max_sources,
    )
    cursor = checkpoint_row(session, checkpoint_id)["cursor"] or {}
    done = list(cursor.get("done") or [])
    challenged = {_site(str(host)) for host in (cursor.get("challenged_hosts") or [])}
    delay = HOST_DELAY_S if host_delay_s is None else host_delay_s
    last_hit: dict[str, float] = {}

    def _pace(host: str) -> None:
        if delay <= 0:
            return
        site = _site(host)
        previous = last_hit.get(site)
        now = time.monotonic()
        if previous is not None:
            wait = delay - (now - previous)
            if wait > 0:
                sleep(wait)
        last_hit[site] = time.monotonic()

    def _save_done() -> None:
        save_checkpoint(
            session,
            checkpoint_id,
            cursor={"done": done, "challenged_hosts": sorted(challenged)},
            records_done=len(done),
            status="running",
            last_natural_key=done[-1] if done else None,
        )
    if transport is None and not finish_stored:
        return {
            "ok": False,
            "reason": "live_http_disabled",
            "run_id": str(run_id),
            "status": run["status"],
            "state": run["state"],
        }
    stored_urls = {
        row["url"]
        for source_id in sources.values()
        for row in _load_fetches(session, source_id)
    }

    def _stored(url: str) -> bool:
        key = url_key(url)
        return any(url_key(item) == key for item in stored_urls)

    def _stop_host(result, site: str) -> None:
        finding = _result_finding(result.note, result.reason)
        if finding in HOST_CHALLENGE and (result.needs_desktop_browser or result.stops_host):
            challenged.add(site)

    def _fetch_target(url: str, source_key: str, key_env: str | None) -> None:
        site = _site(host_of(url))
        if _stored(url):
            if url not in done:
                done.append(url)
                _save_done()
                session.commit()
            return
        if url in done:
            return
        if site in challenged:
            record_unfetched(
                session,
                source_id=sources[source_key],
                url=url,
                egress=egress,
                finding="host_challenged",
            )
            done.append(url)
            _save_done()
            session.commit()
            return
        if transport is None:
            return
        for candidate in archive_fetch_order(url):
            candidate_site = _site(host_of(candidate))
            if candidate_site in challenged:
                break
            _pace(host_of(candidate))
            result = take_sample(
                session,
                source_id=sources[source_key],
                source_key=source_key,
                url=candidate,
                transport=transport,
                store=store,
                egress=egress,
                fetched_at=datetime.now(UTC).replace(microsecond=0),
                browser=browser,
                key_env=key_env,
            )
            _stop_host(result, candidate_site)
            if result.sha256:
                stored_urls.add(result.url or candidate)
                break
            if candidate_site in challenged:
                break
        done.append(url)
        _save_done()
        session.commit()

    for seed in kept:
        _fetch_target(seed.url, seed.source_key, seed.key_env)
    stored_urls = {
        row["url"]
        for source_id in sources.values()
        for row in _load_fetches(session, source_id)
    }
    for seed in kept:
        if seed.role != "index" or not is_spectrum_awards_index(seed.url):
            continue
        if not _stored(seed.url):
            continue
        for url in _award_links(session, sources[seed.source_key], seed.url):
            _fetch_target(url, seed.source_key, seed.key_env)
    grouped: dict[str, list[Seed]] = {}
    for seed in request.seeds:
        grouped.setdefault(seed.source_key, []).append(seed)
    blocked = False
    for source_key, group in sorted(grouped.items()):
        source_id = sources[source_key]
        seed_tuple = tuple(group)
        overflow_here = tuple(seed for seed in overflow if seed.source_key == source_key)
        fetches = _load_fetches(session, source_id)
        observations = _load_observations(session, source_id)
        payload, gaps, lifecycle, confidence = _artifact_for(
            session,
            request=request,
            seeds=seed_tuple,
            fetches=fetches,
            observations=observations,
            overflow=overflow_here,
            agent=agent,
            run_id=str(run_id),
        )
        assert_phase1_payload(session, payload)
        summary: dict[str, int] = {}
        for claim in payload["known_limitations"]:
            summary[claim["basis"]] = summary.get(claim["basis"], 0) + 1
        artifact_id = put_artifact(
            session,
            artifact_type="SourceDiscoverySpec",
            lineage_key=f"{source_key}/discovery",
            payload=payload,
            agent="discovery",
            status="submitted",
            confidence=confidence,
            basis=summary,
        )
        current = first(
            session,
            """
            SELECT lifecycle_state, current_discovery_artifact_id
              FROM registry.source WHERE source_id = :id
            """,
            id=source_id,
        )
        if (
            str(current["current_discovery_artifact_id"] or "") != str(artifact_id)
            or current["lifecycle_state"] != lifecycle
        ):
            exec_(
                session,
                """
                UPDATE registry.source
                   SET current_discovery_artifact_id = :artifact,
                       discovery_confidence = :confidence,
                       lifecycle_state = :life,
                       updated_at = now()
                 WHERE source_id = :id
                """,
                artifact=artifact_id,
                confidence=confidence,
                life=lifecycle,
                id=source_id,
            )
        if lifecycle == "blocked_needs_human":
            blocked = True
        _save_coverage(
            session,
            run_id=run_id,
            source_id=source_id,
            scope_key=str(run["scope_key"]),
            summary={"source_key": source_key, "gaps": len(gaps)},
            gaps=gaps,
        )
    desired_status = "waiting" if blocked else "completed"
    desired_state = "BLOCKED_NEEDS_HUMAN" if blocked else "DISCOVERED"
    fresh = first(session, "SELECT status, state FROM workflow.workflow_run WHERE run_id = :id", id=run_id)
    if fresh["status"] != desired_status or fresh["state"] != desired_state:
        set_run(session, run_id, state=desired_state, status=desired_status)
    if blocked:
        _open_gate(session, run_id, "needs_desktop_browser")
    else:
        _close_gate(session, run_id)
    current_cursor = checkpoint_row(session, checkpoint_id)
    if (
        current_cursor["status"] != "completed"
        or list((current_cursor["cursor"] or {}).get("done") or []) != done
    ):
        save_checkpoint(
            session,
            checkpoint_id,
            cursor={"done": done, "challenged_hosts": sorted(challenged)},
            records_done=len(done),
            status="completed",
            last_natural_key=done[-1] if done else None,
        )
    inventory = render_inventory(session, run_id)
    audit(
        session,
        operator,
        "source.discover",
        str(run["scope_key"]),
        {"run_id": str(run_id), "status": desired_status},
    )
    session.commit()
    reason = discover_reason(desired_status, desired_state)
    return {
        "ok": not blocked,
        "reason": reason,
        "run_id": str(run_id),
        "status": desired_status,
        "state": desired_state,
        "workflow_type": "discover",
        "inventory": inventory,
    }


def render_inventory(session: Session, run_id: UUID) -> str:
    """Plain inventory from the artifact payloads and coverage gaps."""
    run = first(
        session,
        "SELECT scope_key, status, state, input FROM workflow.workflow_run WHERE run_id = :id",
        id=run_id,
    )
    body = _obj(run["input"])
    lines = [
        f"Discovery {run['scope_key']} status {run['status']} state {run['state']}",
        "Queries: " + ("; ".join(body.get("queries") or []) or "(none)"),
    ]
    sources = _sources_from_run(session, run_id)
    for source_key in sorted(sources):
        source_id = sources[source_key]
        source = first(
            session,
            """
            SELECT s.lifecycle_state, a.status AS artifact_status, a.payload
              FROM registry.source s
              LEFT JOIN artifact.artifact a ON a.artifact_id = s.current_discovery_artifact_id
             WHERE s.source_id = :id
            """,
            id=source_id,
        )
        lines.append(
            f"Source {source_key} lifecycle {source['lifecycle_state']} artifact {source['artifact_status']}"
        )
        payload = _obj(source["payload"]) if source["payload"] else {}
        roles = {seed.get("url"): seed.get("role") for seed in payload.get("seeds") or []}
        reasons = {
            item.get("url"): item.get("why")
            for item in payload.get("index_reconciliation") or []
            if item.get("why")
        }
        for claim in payload.get("known_limitations") or []:
            if claim.get("basis") != "observed":
                continue
            evidence = (claim.get("evidence") or [{}])[0]
            line = "  observed {url} role {role} status {status} media {media} sha {sha}".format(
                url=evidence.get("url"),
                role=roles.get(evidence.get("url")),
                status=(evidence.get("locator") or {}).get("http_status"),
                media=(evidence.get("locator") or {}).get("media_type"),
                sha=evidence.get("object_sha256"),
            )
            why = reasons.get(evidence.get("url"))
            if why:
                line = f"{line} why {why}"
            lines.append(line)
        for seed in payload.get("seeds") or []:
            if not any(
                claim.get("basis") == "observed" and seed["url"] in claim.get("statement", "")
                for claim in payload.get("known_limitations") or []
            ):
                lines.append(f"  lead {seed['url']} role {seed.get('role')} basis {seed['basis']}")
        guess = payload.get("template_guess")
        if guess:
            lines.append(f"  template {guess.get('template')} basis {guess.get('basis')}")
        report = first(
            session,
            """
            SELECT gaps FROM quality.coverage_report
             WHERE run_id = :run AND source_id = :source
             ORDER BY generated_at DESC
             LIMIT 1
            """,
            run=run_id,
            source=source_id,
        )
        gap_rows = report["gaps"] if report else []
        if isinstance(gap_rows, str):
            gap_rows = json.loads(gap_rows)
        for gap in gap_rows or []:
            detail = gap.get("detail")
            suffix = f" detail {detail}" if detail else ""
            lines.append(f"  gap {gap.get('why')} {gap.get('what')}{suffix}")
    return "\n".join(lines)


def plan_discover(raw: dict, *, max_sources: int = 25) -> dict[str, Any]:
    """Dry run. No database writes."""
    request = parse_request(raw, max_sources=max_sources)
    kept, overflow = _split(request)
    return {
        "ok": True,
        "dry_run": True,
        "fetch": [seed.url for seed in kept],
        "overflow": [seed.url for seed in overflow],
        "queries": list(request.queries),
    }
