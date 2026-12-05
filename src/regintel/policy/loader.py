"""Load autonomy_policy.yaml into the approved Pydantic model."""

from __future__ import annotations

from pathlib import Path

import yaml

from regintel.config import load_settings
from regintel.contracts.artifacts import AutonomyPolicy


def load_policy(path: Path | None = None) -> AutonomyPolicy:
    policy_path = path or load_settings().policy_path
    data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    return AutonomyPolicy.model_validate(data)
