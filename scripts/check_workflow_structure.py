#!/usr/bin/env python3
"""Check exported n8n workflows for problems that n8n's importer accepts silently.

    python scripts/check_workflow_structure.py workflows   # every .json under a folder
    python scripts/check_workflow_structure.py flow.json --format json

Errors mean the workflow cannot do what it was built to do, or leaks a secret:
  placeholder-node    a No-Op node that still carries another node's settings (its type was lost)
  missing-target      a connection points at a node that is not in the file
  missing-source      connections are listed for a node that is not in the file
  missing-reference   an expression reads a node that is not in the file
  duplicate-name      two nodes share a name (n8n wires connections by name)
  secret              text that looks like a live credential

Warnings are things to clean before sharing the file:
  pinned-data         test data saved in the export, often real customer records
  credential-id       credential IDs from the author's own n8n
  resource-id         a specific Google Sheet or Airtable base

Exit code: 0 clean or warnings only, 1 errors found, 2 nothing could be checked.
Python 3.10+, no dependencies. It reads structure only; it does not run workflows.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections import Counter

NOOP = "n8n-nodes-base.noOp"
SECRETS = re.compile(
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|sk_live_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|AKIA[0-9A-Z]{16}"
    r"|\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b|pat[A-Za-z0-9]{14}\.[a-f0-9]{64}"
)
# $('Name'), $("Name"), $node["Name"], $items("Name")
REFERENCE = re.compile(r"""\$(?:node\s*\[|items\s*\(|\()\s*(['"])((?:\\.|(?!\1).)+)\1\s*[\]),]""")
RESOURCE = re.compile(r"\b1[A-Za-z0-9_-]{43}\b|\bapp(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{14}\b")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def targets(outputs):
    """Yield the node name each connection of one source node points at."""
    if not isinstance(outputs, dict):
        return
    for branches in outputs.values():
        for branch in branches or []:
            for link in branch or []:
                if isinstance(link, dict):
                    yield link.get("node")


def is_workflow(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("nodes"), list) and "connections" in data


def check(workflow: dict) -> list[dict]:
    """Return findings as {level, rule, node, message}."""
    found: list[dict] = []

    def add(level, rule, node, message):
        found.append({"level": level, "rule": rule, "node": node, "message": message})

    nodes = [n for n in workflow["nodes"] if isinstance(n, dict)]
    names = {n.get("name") for n in nodes}

    for name, count in Counter(n.get("name") for n in nodes).items():
        if count > 1:
            add("error", "duplicate-name", name, f"{count} nodes share this name")

    # Only AI nodes have ai_* connections, so a No-Op that has one lost its type even if its settings are empty.
    ai_sources = {source for source, outputs in (workflow.get("connections") or {}).items()
                  if isinstance(outputs, dict) and any(kind.startswith("ai_") for kind in outputs)}
    for node in nodes:
        name, params = node.get("name"), node.get("parameters") or {}
        if node.get("type") == NOOP and params:
            add("error", "placeholder-node", name,
                f"No-Op node still has settings ({', '.join(list(params)[:3])}): its real type was lost")
        elif node.get("type") == NOOP and name in ai_sources:
            add("error", "placeholder-node", name, "No-Op node has an AI connection: its real type was lost")
        is_note = str(node.get("type")).endswith("stickyNote")
        for text in () if is_note else _strings(params):
            for match in REFERENCE.finditer(text):
                ref = re.sub(r"\\(.)", r"\1", match.group(2))
                if ref not in names:
                    add("error", "missing-reference", name, f"expression reads '{ref}', which is not in the file")
        for text in _strings([params, node.get("notes")]):
            if SECRETS.search(text):
                add("error", "secret", name, "contains what looks like a live credential")
            if RESOURCE.search(text):
                add("warning", "resource-id", name, "points at a specific sheet or base")
        for kind, cred in (node.get("credentials") or {}).items():
            if isinstance(cred, dict) and cred.get("id"):
                add("warning", "credential-id", name, f"carries the exporter's {kind} credential ID")

    for source, outputs in (workflow.get("connections") or {}).items():
        if source not in names:
            add("error", "missing-source", source, "has connections but is not in the file")
        for target, count in Counter(t for t in targets(outputs) if t not in names).items():
            add("error", "missing-target", source, f"connects to '{target}', which is not in the file")

    if workflow.get("pinData"):
        add("warning", "pinned-data", None, "saved test data is included")

    unique = {(f["rule"], f["node"], f["message"]): f for f in found}
    return list(unique.values())


def collect(paths: list[pathlib.Path]) -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for path in paths:
        files += sorted(path.rglob("*.json")) if path.is_dir() else [path]
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=pathlib.Path)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--summary", action="store_true", help="print totals only")
    args = parser.parse_args(argv)

    report, totals, checked, broken = {}, Counter(), 0, 0
    for path in collect(args.paths):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as err:
            findings = [{"level": "error", "rule": "unreadable", "node": None, "message": str(err)[:120]}]
        else:
            if not is_workflow(data):
                continue
            findings = check(data)
        checked += 1
        broken += any(f["level"] == "error" for f in findings)
        totals.update({f["rule"] for f in findings})
        if findings:
            report[str(path)] = findings

    if not checked:
        print("No n8n workflows found.", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps({"checked": checked, "with_errors": broken,
                          "files_per_rule": dict(totals), "findings": {} if args.summary else report}, indent=2))
    else:
        if not args.summary:
            for path, findings in report.items():
                print(path)
                for f in findings:
                    where = f" [{f['node']}]" if f["node"] else ""
                    print(f"  {f['level']:<7} {f['rule']}{where}: {f['message']}")
        print(f"\n{checked} checked, {broken} with errors")
        for rule, count in totals.most_common():
            print(f"  {rule}: {count} file{'s' if count != 1 else ''}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
