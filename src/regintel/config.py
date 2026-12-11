"""Process configuration. Production and the dev mock share this code."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    database_url: str
    object_store_url: str
    agent_runtime: str
    history_mode: str
    live_http: bool
    allow_demo_key: bool
    egress: str
    operator: str
    fixtures_dir: Path
    specs_dir: Path
    policy_path: Path
    ecfs_min_interval_s: float
    ecfs_commit_every: int
    browser_mode: str
    worker_lease_s: int
    worker_retry_s: float
    notify_sink: str
    notify_url: str
    notify_file: str
    notify_email: str
    smtp_host: str
    smtp_port: int
    smtp_from: str
    grok_bin: str
    grok_model: str
    grok_timeout_s: int
    browser_403_streak: int

    @property
    def fixture_mode(self) -> bool:
        return not self.live_http


def _agent_runtime() -> str:
    """fixture is tests and CI. grok_cli needs a binary or a key. Otherwise handoff."""
    chosen = os.environ.get("AGENT_RUNTIME", "").strip()
    if chosen:
        return chosen
    if os.environ.get("XAI_API_KEY", "").strip():
        return "grok_cli"
    binary = os.environ.get("REGINTEL_GROK_BIN", "grok")
    if Path(binary).is_file() or shutil.which(binary):
        return "grok_cli"
    return "handoff"


def load_settings() -> Settings:
    root = repo_root()
    history = os.environ.get("REGINTEL_HISTORY_MODE", "sample")
    live = os.environ.get("REGINTEL_LIVE_HTTP", "0") == "1"
    # DEMO_KEY is refused unless a mock run opts in. Sample history alone is not enough:
    # the flag must be set, which the fixture CLI does and production config does not.
    allow_demo = os.environ.get("REGINTEL_ALLOW_DEMO_KEY", "0") == "1"
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL",
            "postgresql+psycopg://regintel:regintel@127.0.0.1:5432/regintel",
        ),
        object_store_url=os.environ.get("OBJECT_STORE_URL", f"file://{root / '.data' / 'objects'}"),
        agent_runtime=_agent_runtime(),
        history_mode=history,
        live_http=live,
        allow_demo_key=allow_demo,
        egress=os.environ.get("REGINTEL_EGRESS", "box"),
        operator=os.environ.get("REGINTEL_OPERATOR", "local"),
        fixtures_dir=Path(os.environ.get("REGINTEL_FIXTURES", str(root / "samples"))),
        specs_dir=Path(os.environ.get("REGINTEL_SPECS", str(root / "specs"))),
        policy_path=Path(os.environ.get("REGINTEL_POLICY", str(root / "policy" / "autonomy_policy.yaml"))),
        ecfs_min_interval_s=float(os.environ.get("REGINTEL_ECFS_MIN_INTERVAL_S", "7.2")),
        ecfs_commit_every=max(1, int(os.environ.get("REGINTEL_ECFS_COMMIT_EVERY", "2000"))),
        browser_mode=os.environ.get("REGINTEL_BROWSER_MODE", "headless"),
        worker_lease_s=max(5, int(os.environ.get("REGINTEL_WORKER_LEASE_S", "300"))),
        worker_retry_s=float(os.environ.get("REGINTEL_WORKER_RETRY_S", "1")),
        notify_sink=os.environ.get("REGINTEL_NOTIFY_SINK", "log"),
        notify_url=os.environ.get("REGINTEL_NOTIFY_URL", ""),
        notify_file=os.environ.get("REGINTEL_NOTIFY_FILE", ""),
        notify_email=os.environ.get("REGINTEL_NOTIFY_EMAIL", ""),
        smtp_host=os.environ.get("REGINTEL_SMTP_HOST", ""),
        smtp_port=int(os.environ.get("REGINTEL_SMTP_PORT", "25")),
        smtp_from=os.environ.get("REGINTEL_SMTP_FROM", ""),
        grok_bin=os.environ.get("REGINTEL_GROK_BIN", "grok"),
        grok_model=os.environ.get("REGINTEL_GROK_MODEL", "grok-4.6"),
        grok_timeout_s=max(1, int(os.environ.get("REGINTEL_GROK_TIMEOUT_S", "600"))),
        browser_403_streak=int(os.environ.get("REGINTEL_BROWSER_403_STREAK", "3")),
    )
