"""The command list `regintel tools --json` prints."""

from __future__ import annotations

import argparse


def tool_catalog(parser: argparse.ArgumentParser) -> list[dict]:
    group = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    catalog = []
    for name, sub in group.choices.items():
        verbs = []
        verb_help: dict[str, str] = {}
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                verbs = sorted(action.choices)
                verb_help = {
                    verb: (choice.description or "")
                    for verb, choice in action.choices.items()
                }
        catalog.append(
            {
                "command": name,
                "help": sub.description or "",
                "verbs": verbs,
                "verb_help": verb_help,
            }
        )
    return catalog
