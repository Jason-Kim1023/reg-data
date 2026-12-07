"""The command list `regintel tools --json` prints."""

from __future__ import annotations

import argparse


def tool_catalog(parser: argparse.ArgumentParser) -> list[dict]:
    group = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    catalog = []
    for name, sub in group.choices.items():
        verbs = []
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                verbs = sorted(action.choices)
        catalog.append({"command": name, "help": sub.description or "", "verbs": verbs})
    return catalog
