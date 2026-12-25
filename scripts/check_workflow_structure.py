#!/usr/bin/env python3
# Copied from https://github.com/lahtiharvey7/n8n-workflow-check (0.1.1, MIT).
"""Find broken or unsafe n8n workflow exports before they are shared or merged.

    python scripts/check_workflow_structure.py workflows/                     check every workflow in a folder
    python scripts/check_workflow_structure.py workflows/ --since origin/main  report only what a change broke

Exit code: 0 no errors, 1 errors found, 2 nothing could be checked.
It reads the files only. It does not run workflows or contact n8n.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

__version__ = "0.1.1"

RULES = {
    "unreadable": ("error", "the file is not valid JSON, so n8n cannot import it"),
    "placeholder-node": ("error", "a No-Op node still carries another node's settings or AI connection"),
    "missing-target": ("error", "a connection points at a node that is not in the workflow"),
    "missing-source": ("error", "connections are listed for a node that is not in the workflow"),
    "missing-reference": ("error", "an expression reads a node that is not in the workflow"),
    "duplicate-name": ("error", "two nodes share a name, and n8n wires connections by name"),
    "duplicate-id": ("error", "two nodes share an ID"),
    "malformed": ("error", "a node or connection lacks something n8n requires, such as a name, type or position"),
    "secret": ("error", "text that looks like a live credential"),
    "type-lost": ("error", "with --since: a working node was turned into a No-Op"),
    "connections-lost": ("error", "with --since: every connection between the remaining nodes is gone"),
    "settings-lost": ("warning", "with --since: a node that had settings now has none"),
    "pinned-data": ("warning", "saved test data is included, often real customer records"),
    "credential-id": ("warning", "a credential ID from the author's own n8n"),
    "resource-id": ("warning", "a specific Google Sheet, Doc or Airtable base"),
}

NOOP = "n8n-nodes-base.noOp"
MAX_INDEX = 1000  # n8n's own limit on inputs and outputs
SECRETS = re.compile(
    r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}|[sr]k_live_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|\bAKIA[0-9A-Z]{16}\b"
    r"|\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b|\bpat[A-Za-z0-9]{14}\.[a-f0-9]{64}"
)
RESOURCE = re.compile(r"\b1[A-Za-z0-9_-]{43}\b|\bapp(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{14}\b")
# $('Name'), $node["Name"], $items("Name")
REFERENCE = re.compile(r"""\$(node\s*(?:\?\.\s*)?\[|items\s*\(|\s*\()\s*(['"`])((?:\\.|(?!\2).)+)\2\s*[\]),]""", re.S)
OWN_DOLLAR = re.compile(r"\b(?:const|let|var)\s+\$\s*=|(?<![\w$.])\$\s*=>|\([^()]{0,80}(?<![\w$])\$\s*(?:,[^()]{0,80})?\)\s*(?:=>|\{)")
CODE_FIELDS = {"jsCode", "functionCode"}
# These nodes resolve {{ }} in these fields even when the value is not marked as an expression.
ALWAYS_RESOLVED = {"query", "sqlQuery", "html"}
RESOLVING_NODES = re.compile(r"(?i)sql|postgres|snowflake|bigquery|cratedb|questdb|timescale|\.(?:html|merge|form)$")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv"}


# --- Reading files ----------------------------------------------------------

def parse(text: str):
    """Return (workflows, problem). A file can hold one workflow or a list of them."""
    text = text.lstrip("\ufeff \t\r\n")
    problem = None
    try:
        data, end = json.JSONDecoder().raw_decode(text)
        extra = text[end:].strip()
        if extra:
            problem = f"{len(extra)} extra characters after the workflow, so n8n cannot import it"
    except RecursionError:
        data, problem = None, "nested too deeply to read"
    except ValueError as err:
        data, problem = None, f"not valid JSON ({err})"
    found = []
    for item in data if isinstance(data, list) else [data]:
        if isinstance(item, dict) and isinstance(item.get("workflow"), dict):
            item = item["workflow"]
        if isinstance(item, dict) and isinstance(item.get("nodes"), list) and "connections" in item:
            found.append(item)
    # Other JSON in the repository is none of our business, even when it is broken.
    if not found and not ('"nodes"' in text and '"connections"' in text):
        problem = None
    return found, problem


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def nodes_of(workflow: dict) -> list[dict]:
    return [n for n in workflow["nodes"] if isinstance(n, dict)]


def name_of(node: dict) -> str:
    return str(node.get("name"))


def links_of(workflow: dict):
    """Yield (source, target, kind) for every connection."""
    for source, outputs in as_dict(workflow.get("connections")).items():
        for kind, branches in as_dict(outputs).items():
            for branch in branches if isinstance(branches, list) else []:
                for link in branch if isinstance(branch, list) else []:
                    if isinstance(link, dict):
                        yield source, str(link.get("node")), str(kind)


def strings(value, field=""):
    """Yield (field name, text) for every string inside a node's settings."""
    stack = [(field, value)]
    while stack:
        field, value = stack.pop()
        if isinstance(value, str):
            yield field, value
        elif isinstance(value, dict):
            stack.extend((str(k), v) for k, v in value.items())
        elif isinstance(value, list):
            stack.extend((field, v) for v in value)


# --- Node references --------------------------------------------------------

def live_references(code: str) -> set[str]:
    """Node names that JavaScript reads, ignoring comments, quoted text and a redefined $ (jQuery, cheerio)."""
    names, i, previous = set(), 0, ""
    own_dollar = bool(OWN_DOLLAR.search(code))
    depth: list[int] = []  # open braces inside each ${ } of a template literal
    in_template = False
    while i < len(code):
        char = code[i]
        if in_template:
            if char == "\\":
                i += 2
            elif char == "`":
                in_template, previous, i = False, "`", i + 1
            elif code.startswith("${", i):
                in_template, i = False, i + 2
                depth.append(0)
            else:
                i += 1
            continue
        if code.startswith("//", i):
            end = code.find("\n", i)
            i = len(code) if end < 0 else end
            continue
        if code.startswith("/*", i):
            end = code.find("*/", i + 2)
            i = len(code) if end < 0 else end + 2
            continue
        if char == "/" and (not previous or previous in "(,=:[!&|?{};+*%~^<>"):
            literal = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/").match(code, i)
            if literal:
                i, previous = literal.end(), "/"
                continue
        if char == "$" and not (i and (code[i - 1] in "$_" or code[i - 1].isalnum())):
            match = REFERENCE.match(code, i)
            if match:
                if not (own_dollar and match.group(1).strip() == "("):
                    names.add(re.sub(r"\\(.)", r"\1", match.group(3)))
                i, previous = match.end(), ")"
                continue
        if char in "'\"":
            i += 1
            while i < len(code) and code[i] != char:
                i += 2 if code[i] == "\\" else 1
            i, previous = i + 1, char
            continue
        if char == "`":
            in_template, i = True, i + 1
            continue
        if depth and char == "{":
            depth[-1] += 1
        elif depth and char == "}":
            if depth[-1] == 0:
                depth.pop()
                in_template, i = True, i + 1
                continue
            depth[-1] -= 1
        if not char.isspace():
            previous = char
        i += 1
    return names


def templates(text: str):
    """Yield the inside of each {{ }}. Plain searches keep this fast on hostile input."""
    end = 0
    while (start := text.find("{{", end)) >= 0 and (end := text.find("}}", start + 2)) >= 0:
        while text.startswith("}", end + 2):  # {{ {a: 1} }}} closes at the last pair
            end += 1
        yield text[start + 2:end]
        end += 2


def references(params, kind: str = "") -> set[str]:
    names: set[str] = set()
    resolving = ALWAYS_RESOLVED if RESOLVING_NODES.search(kind) else ()
    for field, text in strings(params):
        if "$" not in text:
            continue
        if field in CODE_FIELDS:
            names |= live_references(text)
        elif text.startswith("=") or field in resolving:
            for expression in templates(text):
                names |= live_references(expression)
    return names


# --- Checks -----------------------------------------------------------------

def finding(rule, node, message, level=None) -> dict:
    return {"level": level or RULES[rule][0], "rule": rule, "node": node, "message": message}


def looks_live(match: str) -> bool:
    """Skip stand-ins such as sk-xxxxxxxxxxxxxxxxxxxxxxxx and plain words such as sk-reminder-for-customers."""
    return (len(set(match)) >= 10 and len(re.findall(r"\d", match)) >= 2
            and not re.search(r"(?i)your|example|x{6}|placeholder|1234567", match))


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def malformed(workflow: dict):
    """Yield (node, message) for anything the structure check in n8n 2 rejects."""
    optional = {"parameters": dict, "id": str, "disabled": bool}
    for node in workflow["nodes"]:
        if not isinstance(node, dict):
            yield None, "an entry in the node list is not a node"
            continue
        name, position = node.get("name"), node.get("position")
        label = name if isinstance(name, str) and name else None
        for field in ("name", "type"):
            if not isinstance(node.get(field), str) or not node[field]:
                yield label, f"has no {field}"
        if not (isinstance(position, list) and len(position) == 2 and all(map(is_number, position))):
            yield label, "has no valid position"
        for field, kind in optional.items():
            if field in node and not isinstance(node[field], kind):
                yield label, f"has an invalid '{field}'"
        if "typeVersion" in node and not is_number(node["typeVersion"]):
            yield label, "has an invalid 'typeVersion'"

    connections = workflow.get("connections")
    if not isinstance(connections, dict):
        yield None, "the connections are not in the form n8n uses"
    for source, outputs in as_dict(connections).items():
        if not valid_outputs(outputs):
            yield source, "has a connection that is not in the form n8n uses"


def valid_outputs(outputs) -> bool:
    return isinstance(outputs, dict) and all(
        isinstance(branches, list) and all(
            branch is None or isinstance(branch, list) and all(
                isinstance(link, dict)
                and all(isinstance(link.get(field), str) and link[field] for field in ("node", "type"))
                and is_number(link.get("index")) and 0 <= link["index"] <= MAX_INDEX and link["index"] % 1 == 0
                for link in branch)
            for branch in branches)
        for branches in outputs.values())


def check(workflow: dict) -> list[dict]:
    """Return the problems in one workflow as {level, rule, node, message}."""
    found = []
    nodes = nodes_of(workflow)
    connections = as_dict(workflow.get("connections"))
    counts = Counter(name_of(n) for n in nodes)
    links = list(links_of(workflow))
    wired = {name for source, target, _ in links for name in (source, target)}
    ai_sources = {s for s, out in connections.items() if any(str(k).startswith("ai_") for k in as_dict(out))}

    for name, count in counts.items():
        if count > 1:
            found.append(finding("duplicate-name", name, f"{count} nodes share this name"))
    first_with = {}
    for node in nodes:
        if isinstance(node.get("id"), str) and node["id"]:
            first = first_with.setdefault(node["id"], node)
            if first is not node:
                found.append(finding("duplicate-id", name_of(node), f"has the same ID as '{name_of(first)}'"))
    for name, message in malformed(workflow):
        found.append(finding("malformed", name, message))

    links = list(links_of(workflow))
    wired = {name for source, target, _ in links for name in (source, target)}
    ai_sources = {s for s, out in connections.items() if any(str(k).startswith("ai_") for k in as_dict(out))}

    notes = {name_of(n) for n in nodes if str(n.get("type")).endswith("stickyNote")}
    notes -= {name_of(n) for n in nodes if not str(n.get("type")).endswith("stickyNote")}
    for name, count in counts.items():
        if count > 1 and name not in notes:
            found.append(finding("duplicate-name", name, f"{count} nodes share this name"))

    for node in nodes:
        name, kind, params = name_of(node), str(node.get("type")), node.get("parameters")
        if kind == NOOP and params:
            fields = ", ".join(sorted(params)[:3]) if isinstance(params, dict) else "values"
            found.append(finding("placeholder-node", name, f"No-Op node still has settings ({fields}): its real type was lost"))
        elif kind == NOOP and name in ai_sources:
            found.append(finding("placeholder-node", name, "No-Op node has an AI connection: its real type was lost"))

        if not kind.endswith("stickyNote"):
            code = " ".join(t for f, t in strings(params) if f in CODE_FIELDS)
            # n8n never runs a disabled or unconnected node, and a try block can survive a missing one.
            idle = bool(node.get("disabled")) or (len(nodes) > 1 and name not in wired)
            tolerant = idle or bool(re.search(r"\btry\s*\{", code))
            for ref in sorted(references(params, kind) - set(counts)):
                found.append(finding("missing-reference", name, f"reads '{ref}', which is not in the workflow",
                                     "warning" if tolerant else None))

        for _, text in strings([params, node.get("notes")]):
            if any(looks_live(m.group()) for m in SECRETS.finditer(text)):
                found.append(finding("secret", name, "contains what looks like a live credential"))
            if RESOURCE.search(text):
                found.append(finding("resource-id", name, "points at a specific sheet, document or base"))
        for service, credential in as_dict(node.get("credentials")).items():
            if as_dict(credential).get("id"):
                found.append(finding("credential-id", name, f"carries the exporter's {service} credential ID"))

    fed = {(target, kind) for source, target, kind in links if source in counts}
    for source in connections:
        if source not in counts:
            cut_off = sorted({t for s, t, kind in links if s == source and t in counts and (t, kind) not in fed})
            effect = f", so '{cut_off[0]}' no longer gets its input" if cut_off else ""
            found.append(finding("missing-source", source, f"has connections but is not in the workflow{effect}"))
    for source, target, _ in links:
        if target not in counts:
            found.append(finding("missing-target", source, f"connects to '{target}', which is not in the workflow"))

    if workflow.get("pinData"):
        found.append(finding("pinned-data", None, "saved test data is included"))
    return list({(f["rule"], f["node"], f["message"]): f for f in found}.values())


def compare(before: dict, after: dict) -> list[dict]:
    """Return what a change lost, even when the new file looks valid on its own."""
    found = []
    old_nodes, new_nodes = nodes_of(before), nodes_of(after)
    by_id = {str(n["id"]): n for n in new_nodes if n.get("id")}
    by_name = {name_of(n): n for n in new_nodes}
    renamed = {}
    for old in old_nodes:
        new = by_name.get(name_of(old)) or by_id.get(str(old.get("id")))
        if not new:
            continue
        renamed[name_of(old)] = name_of(new)
        old_type, new_type = str(old.get("type")), str(new.get("type"))
        if old_type != NOOP and new_type == NOOP:
            found.append(finding("type-lost", name_of(new), f"was {old_type}, now a No-Op that does nothing"))
        elif old.get("parameters") and not new.get("parameters") and old_type == new_type:
            found.append(finding("settings-lost", name_of(new), "had settings before this change and now has none"))

    surviving = {(renamed[s], renamed[t]) for s, t, _ in links_of(before) if s in renamed and t in renamed}
    names = set(by_name)
    kept = {(s, t) for s, t, _ in links_of(after) if s in names and t in names}
    if len(surviving) >= 2 and not kept:
        found.append(finding("connections-lost", None, f"all {len(surviving)} connections between the remaining nodes are gone"))
    return found


# --- Git --------------------------------------------------------------------

def git(folder: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(folder), "-c", "core.quotePath=false", *args],
                          capture_output=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise RuntimeError(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "git failed")
    return done.stdout


class History:
    """The state of the files at an earlier commit."""

    def __init__(self, ref: str, folder: Path):
        if ref.startswith("-"):
            raise RuntimeError(f"not a commit: {ref}")
        self.root = Path(git(folder, "rev-parse", "--show-toplevel").strip()).resolve()
        commit = git(self.root, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        try:  # Compare with where this branch started, not with work merged since.
            commit = git(self.root, "merge-base", commit, "HEAD").strip()
        except RuntimeError:  # A shallow clone has no common history; the commit itself is close enough.
            pass
        self.commit, self.old_path = commit, {}
        fields = git(self.root, "diff", "--name-status", "-z", "-M", commit, "--").split("\0")
        while len(fields) > 1:
            status = fields.pop(0)
            old = fields.pop(0)
            new = fields.pop(0) if status[:1] in "RC" else old
            self.old_path[new] = None if status[:1] == "A" else old
        for new in git(self.root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
            if new:
                self.old_path[new] = None

    def changed(self, path: Path) -> bool:
        return self.key(path) in self.old_path

    def key(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def text(self, path: Path) -> str | None:
        old = self.old_path[self.key(path)]
        return git(self.root, "show", f"{self.commit}:{old}") if old else None


# --- Command line -----------------------------------------------------------

def collect(paths: list[Path]) -> list[Path]:
    files: dict[Path, None] = {}
    for path in paths:
        if path.is_dir():
            for folder, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                files.update((Path(folder, n), None) for n in sorted(names) if n.lower().endswith(".json"))
        else:
            files[path] = None
    return list(files)


def examine(path: Path, history: History | None) -> list[dict] | None:
    """Return a file's problems, or None if it holds no workflow."""
    workflows, problem = parse(path.read_text(encoding="utf-8", errors="replace"))
    if not workflows and not problem:
        return None
    found = [finding("unreadable", None, problem)] if problem else []
    for workflow in workflows:
        found += check(workflow)
    if history is None:
        return found

    old_text = history.text(path)
    old, old_problem = parse(old_text) if old_text is not None else ([], None)
    known = {(f["rule"], f["node"], f["message"]) for w in old for f in check(w)}
    if old_problem:
        known |= {(f["rule"], f["node"], f["message"]) for f in found if f["rule"] == "unreadable"}
    found = [f for f in found if (f["rule"], f["node"], f["message"]) not in known]
    if len(old) == len(workflows):
        for before, after in zip(old, workflows):
            lost = compare(before, after)
            types = {f["node"] for f in lost if f["rule"] == "type-lost"}  # Say it once.
            found = [f for f in found if not (f["rule"] == "placeholder-node" and f["node"] in types)] + lost
    return found


def clean(text) -> str:
    """Keep control characters in a node name from reaching the terminal."""
    return "".join(c if c.isprintable() else " " for c in str(text))


def escape(text, prop=False) -> str:
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def main(argv: list[str] | None = None) -> int:
    rules = "\n".join(f"  {rule:<18} {level:<8} {text}" for rule, (level, text) in RULES.items())
    parser = argparse.ArgumentParser(prog="check_workflow_structure.py", description=__doc__, epilog=f"rules:\n{rules}",
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path, help="workflow files or folders")
    parser.add_argument("--since", metavar="COMMIT", help="report only problems introduced after this commit or branch")
    parser.add_argument("--ignore", metavar="RULE", action="append", default=[], choices=sorted(RULES), help="skip a rule (repeatable)")
    parser.add_argument("--strict", action="store_true", help="treat warnings as errors")
    parser.add_argument("--summary", action="store_true", help="print totals only")
    parser.add_argument("--allow-empty", action="store_true", help="succeed when there is no workflow to check")
    parser.add_argument("--format", choices=("text", "json", "github"), default="text", help="github prints annotations for GitHub Actions")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    def stop(message: str) -> int:
        print(f"n8n-workflow-check: {message}", file=sys.stderr)
        return 2

    missing = [str(p) for p in args.paths if not p.exists()]
    if missing:
        return stop(f"no such file or folder: {', '.join(missing)}")
    files, history = collect(args.paths), None
    if args.since:
        first = args.paths[0]
        try:
            history = History(args.since, first if first.is_dir() else first.resolve().parent)
            files = [f for f in files if history.changed(f)]
        except (RuntimeError, ValueError, OSError) as err:
            return stop(f"--since {args.since}: {err}")

    report, totals, checked, broken = {}, Counter(), 0, 0
    for path in files:
        try:
            found = examine(path, history)
        except OSError as err:
            found = [finding("unreadable", None, err.strerror or "could not be read")]
        if found is None:
            continue
        found = [f for f in found if f["rule"] not in args.ignore]
        if args.strict:
            found = [{**f, "level": "error"} for f in found]
        checked += 1
        broken += any(f["level"] == "error" for f in found)
        totals.update({f["rule"] for f in found})
        if found:
            report[path.as_posix()] = sorted(found, key=lambda f: f["level"])

    if not checked and not args.since and not args.allow_empty:
        return stop("no n8n workflows found")
    if args.format == "json":
        print(json.dumps({"checked": checked, "with_errors": broken, "files_per_rule": dict(totals),
                          "findings": {} if args.summary else report}, indent=2))
        return 1 if broken else 0

    for path, found in {} if args.summary else report.items():
        if args.format == "github":
            for f in found:
                where = f"{f['node']}: " if f["node"] else ""
                print(f"::{f['level']} file={escape(path, True)},title={escape('n8n ' + f['rule'], True)}::{escape(clean(where + f['message']))}")
        else:
            print(clean(path))
            for f in found:
                where = f" [{clean(f['node'])}]" if f["node"] else ""
                print(f"  {f['level']:<7} {f['rule']}{where}: {clean(f['message'])}")
    noun = "changed workflow file" if args.since else "workflow file"
    print(f"\n{checked} {noun}{'' if checked == 1 else 's'} checked, {broken} with errors")
    for rule, count in totals.most_common():
        print(f"  {rule}: {count} file{'' if count == 1 else 's'}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
