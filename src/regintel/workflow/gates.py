"""Autonomy gates. Hard rules win. Unknown rules fail closed.

The `when` strings in autonomy_policy.yaml are the approved predicates. They are
implemented by id below (not eval) so a policy edit cannot become arbitrary code.
A hard rule whose id is not implemented blocks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from regintel.contracts.artifacts import AutonomyPolicy

Decision = Literal["auto", "human", "human_quick", "block", "auto_if_validator_pass", "auto_if_score_ge_0_97"]


@dataclass(frozen=True)
class GateResult:
    gate: str
    decision: str  # auto | human_required | block
    policy_key: str
    reason: str


def _hard_rule_fires(rule_id: str, ctx: dict[str, Any]) -> bool:
    """Return True when the approved predicate matches. Unknown ids fail closed."""
    if rule_id == "no_access_bypass":
        return ctx.get("access_barrier") in {
            "captcha",
            "login_required",
            "explicit_access_control",
            "tos_prohibits",
        }
    if rule_id == "no_write_methods":
        methods = [m.upper() for m in ctx.get("allowed_methods") or []]
        return any(m not in {"GET", "HEAD"} for m in methods)
    if rule_id == "large_schema_change":
        return ctx.get("change_size") == "large"
    if rule_id == "destructive_migration":
        return ctx.get("backward_compatible") is False
    if rule_id == "new_jurisdiction_pii":
        return ctx.get("data_protection_regime") not in (None, "none") and bool(ctx.get("first_source"))
    if rule_id == "egress_blocked":
        # Approved predicate: a 401/403 observed from the vm egress.
        for barrier in ctx.get("observed_barriers") or []:
            if barrier.get("status") in (401, 403) and barrier.get("egress") == "vm":
                return True
        return False
    if rule_id == "no_crafted_internal_rpc":
        return bool(ctx.get("crafted_internal_rpc"))
    if rule_id == "spends_money":
        return bool(ctx.get("spends_money"))
    # Fail closed.
    return True


def evaluate_hard_rules(policy: AutonomyPolicy, ctx: dict[str, Any]) -> GateResult | None:
    for rule in policy.hard_rules:
        if _hard_rule_fires(rule.id, ctx):
            decision = "block" if rule.decision == "block" else "human_required"
            return GateResult(
                gate="hard_rule",
                decision=decision,
                policy_key=f"hard_rules.{rule.id}",
                reason=rule.when,
            )
    return None


def _mode_to_decision(mode: str, *, validator_passed: bool | None, score: float | None) -> str:
    if mode == "block":
        return "block"
    if mode == "auto":
        return "auto"
    if mode == "human":
        return "human_required"
    if mode == "human_quick":
        return "human_required"
    if mode == "auto_if_validator_pass":
        return "auto" if validator_passed else "human_required"
    if mode == "auto_if_score_ge_0_97":
        return "auto" if score is not None and score >= 0.97 else "human_required"
    return "human_required"


def evaluate_gate(
    policy: AutonomyPolicy,
    gate: str,
    ctx: dict[str, Any],
    *,
    profile: str | None = None,
) -> GateResult:
    """Evaluate one gate. Hard rules are checked first on every call."""
    blocked = evaluate_hard_rules(policy, ctx)
    if blocked is not None:
        return blocked

    profile_name = profile or policy.active_profile
    gates = policy.profiles[profile_name].gates
    if gate not in gates:
        return GateResult(gate, "human_required", f"{profile_name}.{gate}", "unknown gate fails closed")
    cfg = gates[gate]
    extras = dict(cfg.model_extra or {})

    mode: str | None = None
    # Selector-style overrides: fetch_mode.browser, connector.bulk_file, template.custom_plugin.
    for key, override in cfg.overrides.items():
        kind, _, value = key.partition(".")
        if kind and ctx.get(kind) == value:
            mode = override
            break
    if mode is None and ctx.get("change_size") and ctx["change_size"] in extras:
        mode = extras[ctx["change_size"]]
    if mode is None and ctx.get("severity") and ctx["severity"] in extras:
        mode = extras[ctx["severity"]]
    if mode is None and ctx.get("match_rule") and ctx["match_rule"] in extras:
        mode = extras[ctx["match_rule"]]
    if mode is None:
        mode = cfg.default or "human"

    decision = _mode_to_decision(
        mode,
        validator_passed=ctx.get("validator_passed"),
        score=ctx.get("score"),
    )
    return GateResult(gate, decision, f"{profile_name}.{gate}", mode)
