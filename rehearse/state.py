#!/usr/bin/env python3
"""Rehearsal helper: what a build reports about its data, and the shape of what it wrote.

    state.py collect   --out report.json --profiles default,work --skill NAME
    state.py compare   before.json after.json [--grown SESSION=N ...] [--new PROFILE=N ...]
    state.py sent      --log requests.jsonl --report before.json --profile P --session ID --text "..."
    state.py shape     --home /home/tester --out shape.json
    state.py shapediff fork-shape.json official-shape.json

collect  asks the installed `hermes` for its session list, every transcript and title, the
         profile list and the skill list, and stores the answers as JSON.
compare  two such reports by content: same sessions, same titles, transcripts equal message by
         message (role and text). --grown says a session must now be the old transcript plus
         exactly N new messages; --new says a profile must have exactly N more sessions.
sent     checks, in the fake model's request log, that the turn with the given text carried
         the session's stored history, in order.
shape    records the shape of a home: file names (ids, hashes and times normalised), the schema
         of every SQLite file, the key paths of every JSON/YAML state file, and the short
         enum-like strings stored in database rows. Never the values of anything else.
shapediff compares two shapes and prints one line per difference. Exit 1 when a FAIL line is
         printed, 3 when there is no FAIL but at least one REVIEW line (needs a person's accept).

collect and shape run inside the container (shape needs PyYAML, which the image has);
compare, sent and shapediff need only the standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------------------------------------------------------------- collect ----


def hermes(*args: str, profile: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["hermes", *(["-p", profile] if profile else []), *args]   # explicit, even for default
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)


def parse_session_list(text: str) -> list[dict]:
    """Rows of `hermes sessions list`: the cells by header column, minus the relative time."""
    lines = text.splitlines()
    rule = next((i for i, line in enumerate(lines) if line.startswith("─")), None)
    if rule is None or rule == 0:
        return []
    header = lines[rule - 1]
    starts = [m.start() for m in re.finditer(r"\S+(?: \S+)*", header)]
    names = [m.group(0) for m in re.finditer(r"\S+(?: \S+)*", header)]
    rows = []
    for line in lines[rule + 1:]:
        if not line.strip() or "use --limit" in line:
            continue
        cells = {}
        for index, name in enumerate(names):
            end = starts[index + 1] if index + 1 < len(starts) else None
            cells[name] = line[starts[index]:end].strip()
        cells.pop("Last Active", None)
        if cells.get("ID"):
            rows.append(cells)
    return rows


def message_text(content) -> str:
    if content is None:
        return ""
    return content if isinstance(content, str) else json.dumps(content, sort_keys=True, ensure_ascii=False)


def collect(args) -> int:
    report: dict = {"profiles": {}, "errors": []}
    version = hermes("--version")
    report["version"] = next((line for line in version.stdout.splitlines() if line.startswith("Hermes Agent v")), "")
    listing = hermes("profile", "list")
    names = []
    for line in listing.stdout.splitlines():
        match = re.match(r"^\s*◆?\s*([a-z0-9][a-z0-9_-]*)\s{2,}", line)
        if match:
            names.append(match.group(1))
    report["profiles_listed"] = sorted(names)
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    report["profile_dirs"] = sorted(p.name for p in (home / "profiles").glob("*") if p.is_dir())
    for profile in args.profiles.split(","):
        entry: dict = {"sessions": {}}
        listed = hermes("sessions", "list", "--all", "--limit", "500", profile=profile)
        if listed.returncode != 0:
            report["errors"].append(f"{profile}: sessions list exited {listed.returncode}: {listed.stderr[-400:]}")
        entry["listed"] = parse_session_list(listed.stdout)
        exported = hermes("sessions", "export", "-", "--format", "jsonl", profile=profile)
        if exported.returncode != 0:
            report["errors"].append(f"{profile}: sessions export exited {exported.returncode}: {exported.stderr[-400:]}")
        for line in exported.stdout.splitlines():
            if not line.startswith("{"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                report["errors"].append(f"{profile}: unreadable export line: {line[:120]}")
                continue
            entry["sessions"][row["id"]] = {
                "title": row.get("title"),
                "fields": {key: row.get(key) for key in ("source", "created_source", "title_source", "model",
                                                         "profile_name", "parent_session_id", "archived", "hidden")},
                "messages": [[m.get("role"), message_text(m.get("content"))] for m in row.get("messages") or []],
            }
        report["profiles"][profile] = entry
    if args.skill:
        path = home / "skills" / args.skill / "SKILL.md"
        shown = hermes("skills", "list", profile="default")
        report["skill"] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
            "listed": any(args.skill in line and "enabled" in line for line in shown.stdout.splitlines()),
        }
    Path(args.out).write_text(json.dumps(report, indent=1, ensure_ascii=False))
    for error in report["errors"]:
        print(error)
    count = sum(len(p["sessions"]) for p in report["profiles"].values())
    print(f"collected: {report['version']} | {count} session(s) in {len(report['profiles'])} profile(s)")
    return 1 if report["errors"] else 0


# ---------------------------------------------------------------- compare ----


def short(text: str, limit: int = 100) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def compare(args) -> int:
    before, after = (json.loads(Path(p).read_text()) for p in (args.before, args.after))
    grown = dict((item.split("=")[0], int(item.split("=")[1])) for item in args.grown or [])
    extra = dict((item.split("=")[0], int(item.split("=")[1])) for item in args.new or [])
    out: list[str] = []
    for key in ("profiles_listed", "profile_dirs", "skill"):
        if before.get(key) != after.get(key):
            out.append(f"{key}: before {before.get(key)!r}, after {after.get(key)!r}")
    for profile in sorted(set(before["profiles"]) | set(after["profiles"])):
        old, new = before["profiles"].get(profile), after["profiles"].get(profile)
        if old is None or new is None:
            out.append(f"profile {profile}: reported only {'before' if new is None else 'after'}")
            continue
        for what, old_ids, new_ids in (
            ("session list", [r["ID"] for r in old["listed"]], [r["ID"] for r in new["listed"]]),
            ("exported sessions", list(old["sessions"]), list(new["sessions"])),
        ):
            missing = sorted(set(old_ids) - set(new_ids))
            added = sorted(set(new_ids) - set(old_ids))
            if missing:
                out.append(f"{profile}: {what}: no longer there: {', '.join(i[:22] for i in missing)}")
            if len(added) != extra.get(profile, 0):
                out.append(f"{profile}: {what}: {len(added)} new session(s), expected {extra.get(profile, 0)}")
        old_rows = {r["ID"]: r for r in old["listed"]}
        for row in new["listed"]:
            if row["ID"] in old_rows and row != old_rows[row["ID"]]:
                out.append(f"{profile}: list row of {row['ID'][:22]} changed: {old_rows[row['ID']]} -> {row}")
        for sid, was in old["sessions"].items():
            now = new["sessions"].get(sid)
            if now is None:
                continue
            if was["title"] != now["title"]:
                out.append(f"{profile}: {sid[:22]}: title {was['title']!r} -> {now['title']!r}")
            for field, value in was["fields"].items():
                if now["fields"].get(field) != value:
                    out.append(f"{profile}: {sid[:22]}: {field} {value!r} -> {now['fields'].get(field)!r}")
            more = grown.get(sid, 0)
            if len(now["messages"]) != len(was["messages"]) + more:
                out.append(f"{profile}: {sid[:22]}: {len(was['messages'])} message(s) before, {len(now['messages'])} "
                           f"after, expected {len(was['messages']) + more}")
            for index, (a, b) in enumerate(zip(was["messages"], now["messages"])):
                if a != b:
                    out.append(f"{profile}: {sid[:22]}: message {index + 1} differs: "
                               f"{a[0]}: {short(a[1])!r} -> {b[0]}: {short(b[1])!r}")
    for sid in grown:
        if not any(sid in p["sessions"] for p in after["profiles"].values()):
            out.append(f"session {sid[:22]} that should have grown is not reported")
    print("\n".join(out) if out else "no differences")
    return 1 if out else 0


def sent(args) -> int:
    """Did the turn with this text carry the session's stored history, in order?"""
    report = json.loads(Path(args.report).read_text())
    stored = report["profiles"][args.profile]["sessions"][args.session]["messages"]
    expected = [[role, text] for role, text in stored if role in ("user", "assistant")] + [["user", args.text]]
    request = None
    for line in Path(args.log).read_text().splitlines():
        entry = json.loads(line)
        users = [m["text"] for m in entry.get("messages") or [] if m["role"] == "user"]
        # startswith: a build may append a bracketed system note to the newest user turn
        if entry.get("method") == "POST" and users and users[-1].startswith(args.text):
            request = entry
    if request is None:
        print(f"the model never received a turn ending in {args.text!r}")
        return 1
    got = [[m["role"], m["text"]] for m in request["messages"] if m["role"] in ("user", "assistant")]
    if got and got[-1][0] == "user" and got[-1][1].startswith(args.text):
        got[-1][1] = args.text
    if got == expected:
        print(f"the model received the {len(expected) - 1} stored message(s) and the new one, in order")
        return 0
    print("the history sent to the model is not the stored transcript plus the new turn:")
    for index in range(max(len(got), len(expected))):
        a = expected[index] if index < len(expected) else ["-", "(nothing)"]
        b = got[index] if index < len(got) else ["-", "(nothing)"]
        print(f"  {index + 1}. {'ok ' if a == b else 'DIFF'} stored {a[0]}: {short(a[1], 60)!r} | sent {b[0]}: {short(b[1], 60)!r}")
    return 1


# ------------------------------------------------------------------ shape ----

# Never walked: code, toolchains and package stores (re-creatable, and not what a build "writes").
PRUNE_PATHS = {".hermes/hermes-agent", ".hermes/tools", ".hermes/installs", ".hermes/node", ".cache", ".local/share",
               "rehearsal", "work",
               # The release's own per-process copies of provider plugins, under names drawn at random
               # ("one directory per process, live or left by a crash, rebuilt from plugins/":
               # hermes_cli/home_data_layout.py). Official leaves them out of backups and transfers.
               ".hermes/runtime/provider-plugins"}
PRUNE_NAMES = {"node_modules", ".git", "__pycache__", "site-packages",
               # The update check's cache: written by the official updater (which no patch may
               # touch, see `frozen` in config.toml) and shaped by the feed's state at that moment
               # (a candidate has no published release yet), not by the build.
               "source-checks",
               # The updater's receipts: also written only by the official updater (`hermes_cli/update_*.py`
               # is frozen), and shaped by which update action ran last in that home and when (a
               # background sync's receipt may or may not exist yet at capture), not by the build.
               "update_receipts"}
PRUNE_UNDER_CACHE = {"uv", "pnpm", "partials", "scratch"}
# Liveness markers of a running process, not state.
RUNTIME = re.compile(r"(\.pid|\.lock|\.sock|-shm|-wal|\.heartbeat|\.tmp|heartbeat|ticker_last_success)$")
NORMALISE = [
    # every named profile is one kind of home: what one profile holds, any profile may hold
    (re.compile(r"^\.hermes/profiles/[^/]+/"), ".hermes/profiles/<profile>/"),
    (re.compile(r"local-[0-9a-f]{64}"), "<session>"),
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\d{8}[-T]\d{6}Z?"), "<time>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}"), "<date>"),
    (re.compile(r"(?<![0-9a-zA-Z])[0-9a-f]{12,}(?![0-9a-zA-Z])"), "<hex>"),
    (re.compile(r"(?<![A-Za-z0-9.])\d{2,}(?![A-Za-z0-9.])"), "<n>"),
]
ENUM = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/ -]{0,39}$")
VERSION_KEY = re.compile(r"(^|[._])(_?config_version|schema_?version|schemaVersion|schema|user_version|version)$")


def norm(text: str) -> str:
    for pattern, token in NORMALISE:
        text = pattern.sub(token, text)
    return text


def enum_like(value) -> bool:
    if not isinstance(value, str) or not ENUM.match(value):
        return False
    if re.search(r"\d{5,}", value) or re.fullmatch(r"[0-9a-f]{8,}", value):
        return False
    return norm(value) == value and "/" not in value[:1] and not value.startswith(("http", "/"))


def key_paths(value, prefix: str, paths: set, enums: dict, versions: dict) -> None:
    """Key paths of a JSON/YAML value: keys, not values; list indexes collapsed to []."""
    if isinstance(value, dict):
        for key, item in value.items():
            key = str(key)
            name = "<path>" if key.startswith("/") else norm(key)
            path = f"{prefix}.{name}" if prefix else name
            paths.add(path)
            if VERSION_KEY.search(path) and isinstance(item, (int, str)) and not isinstance(item, bool):
                versions[path] = item
            key_paths(item, path, paths, enums, versions)
    elif isinstance(value, list):
        path = f"{prefix}[]"
        if value:
            paths.add(path)
        for item in value:
            key_paths(item, path, paths, enums, versions)
    elif enum_like(value):
        enums.setdefault(prefix, set()).add(value)


def sqlite_shape(path: Path) -> dict:
    """Schema, version markers and enum-like stored strings of one SQLite file (read from a copy)."""
    shape: dict = {"objects": {}, "columns": {}, "versions": {}, "enums": {}, "json": {}}
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "copy.db"
        # SQLite's online backup: a consistent snapshot even while a process writes the file.
        # Only when the live file cannot be opened is it copied with its WAL (best effort).
        try:
            source = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
            target = sqlite3.connect(str(copy))
            with target:
                source.backup(target)
            source.close()
            target.close()
        except sqlite3.Error:
            shutil.copy2(path, copy)
            if Path(str(path) + "-wal").exists():
                shutil.copy2(str(path) + "-wal", str(copy) + "-wal")
        con = sqlite3.connect(str(copy), timeout=10)
        try:
            shape["versions"]["PRAGMA user_version"] = con.execute("PRAGMA user_version").fetchone()[0]
            tables = []
            for kind, name, table, sql in con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"):
                shape["objects"][f"{kind} {name}"] = {"on": table, "sql": " ".join((sql or "").split())}
                if kind == "table":
                    tables.append((name, (sql or "").upper().startswith("CREATE VIRTUAL")))
            shadows = {name for name, virtual in tables if virtual}
            for name, virtual in tables:
                quoted = '"' + name.replace('"', '""') + '"'
                try:
                    columns = con.execute(f"PRAGMA table_xinfo({quoted})").fetchall()
                except sqlite3.Error as error:
                    shape["columns"][name] = {"(unreadable)": str(error)}
                    continue
                shape["columns"][name] = {c[1]: f"{c[2]} notnull={c[3]} default={c[4]} pk={c[5]}" for c in columns}
                if virtual or any(name.startswith(s + "_") for s in shadows):
                    continue
                try:
                    count = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
                except sqlite3.Error:
                    continue
                if re.search(r"version|migrat|meta", name, re.I) and count <= 500:
                    # A version table (one number per row) or a key/value store: small numbers
                    # are version and migration markers and are compared by value; every other
                    # row counts as a key that exists (its JSON value is walked further down).
                    for row in con.execute(f"SELECT * FROM {quoted}").fetchall():
                        if len(row) == 1 and isinstance(row[0], int):
                            shape["versions"].setdefault(f"rows of {name}", []).append(row[0])
                        elif len(row) >= 2 and isinstance(row[0], str):
                            key, value = norm(row[0]), row[1]
                            if key == row[0] and (isinstance(value, int) or (
                                    isinstance(value, str) and re.fullmatch(r"\d{1,6}(\.\d{1,6}){0,3}", value))):
                                shape["versions"][f"{name}[{key}]"] = value
                            else:
                                shape["json"].setdefault(f"{name} (row keys)", set()).add(key)
                for column in columns:
                    col = '"' + column[1].replace('"', '""') + '"'
                    try:
                        values = [r[0] for r in con.execute(f"SELECT DISTINCT {col} FROM {quoted} LIMIT 500")]
                    except sqlite3.Error:
                        continue
                    where = f"{name}.{column[1]}"
                    for value in values:
                        if isinstance(value, str) and value[:1] in "{[":
                            try:
                                parsed = json.loads(value)
                            except ValueError:
                                continue
                            paths: set = set()
                            enums: dict = {}
                            key_paths(parsed, "", paths, enums, {})
                            shape["json"].setdefault(where, set()).update(paths)
                            for sub, found in enums.items():
                                shape["enums"].setdefault(f"{where}:{sub}", set()).update(found)
                        elif enum_like(value):
                            shape["enums"].setdefault(where, set()).add(value)
        finally:
            con.close()
    return shape


def shape(args) -> int:
    import yaml  # PyYAML, present in the rehearsal image

    home = Path(args.home)
    result: dict = {"files": set(), "runtime": set(), "sqlite": {}, "keys": {}, "versions": {}, "enums": {},
                    "unreadable": []}
    for root, dirs, files in os.walk(home):
        rel_root = Path(root).relative_to(home)
        parts = rel_root.parts
        keep = []
        for name in dirs:
            rel = str(rel_root / name) if parts else name
            if rel in PRUNE_PATHS or name in PRUNE_NAMES:
                continue
            if "cache" in parts[-1:] and name in PRUNE_UNDER_CACHE:
                continue
            keep.append(name)
        dirs[:] = sorted(keep)
        in_skills = "skills" in parts
        if len(files) > 300:
            result["files"].add(norm(str(rel_root)) + "/*")
            continue
        for name in sorted(files):
            if in_skills and name != "SKILL.md":
                continue
            path = Path(root) / name
            rel = str(rel_root / name) if parts else name
            label = norm(rel)
            if RUNTIME.search(name):
                result["runtime"].add(label)
                continue
            result["files"].add(label)
            try:
                with open(path, "rb") as handle:
                    magic = handle.read(16)
                size = path.stat().st_size
            except OSError:
                continue
            try:
                if magic.startswith(b"SQLite format 3"):
                    found = sqlite_shape(path)
                    merged = result["sqlite"].setdefault(label, {"objects": {}, "columns": {}, "versions": {},
                                                                 "enums": {}, "json": {}})
                    for key in ("objects", "columns", "versions"):
                        merged[key].update(found[key])
                    for key in ("enums", "json"):
                        for where, values in found[key].items():
                            merged[key].setdefault(where, set()).update(values)
                    continue
                if "cache" in parts or size > 4 * 1024 * 1024:
                    continue
                suffix = path.suffix.lower()
                documents = []
                if suffix in (".yaml", ".yml"):
                    documents = [yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))]
                elif suffix == ".json":
                    documents = [json.loads(path.read_text(encoding="utf-8", errors="replace") or "null")]
                elif suffix == ".jsonl":
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:5000]
                    documents = [json.loads(line) for line in lines if line.strip()]
                elif name == ".env":
                    text = path.read_text(encoding="utf-8", errors="replace")
                    documents = [{m.group(1): None for m in re.finditer(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", text, re.M)}]
                else:
                    continue
                paths = result["keys"].setdefault(label, set())
                enums: dict = {}
                versions: dict = {}
                for document in documents:
                    key_paths(document, "", paths, enums, versions)
                for where, value in versions.items():
                    result["versions"][f"{label}:{where}"] = value
                for where, values in enums.items():
                    result["enums"].setdefault(f"{label}:{where}", set()).update(values)
            except Exception as error:  # a file that cannot be read is reported, not fatal
                result["unreadable"].append(f"{label}: {type(error).__name__}: {error}")

    def plain(value):
        if isinstance(value, set):
            return sorted(value)
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        return value

    Path(args.out).write_text(json.dumps(plain(result), indent=1, sort_keys=True, ensure_ascii=False))
    print(f"shape: {len(result['files'])} file name(s), {len(result['sqlite'])} SQLite file(s), "
          f"{len(result['keys'])} JSON/YAML file(s), {len(result['unreadable'])} unreadable")
    for line in result["unreadable"]:
        print(f"  unreadable: {line}")
    return 0


# -------------------------------------------------------------- shapediff ----


PROFILE_HOME = ".hermes/profiles/<profile>/"  # NORMALISE's name for any named profile's home
# Files official's own gateway writes once per served home on its housekeeping tick (the plugin update
# check: hermes_cli/plugins_cadence.py, reached through profile_scoped_chore in gateway/run.py). A profile
# created during the drill gets them one tick later, so which leg has them at the capture is timing.
PER_HOME_TICK_FILES = {"plugin-update-checks/last-run", "plugin-update-checks/results.json"}


def official_writes_per_home(path: str, fork: dict, official: dict) -> bool:
    """A profile's copy of a per-home tick file, when official wrote that file in its default home in this
    run and the build's copy holds no key official's does not."""
    if not path.startswith(PROFILE_HOME) or path[len(PROFILE_HOME):] not in PER_HOME_TICK_FILES:
        return False
    twin = ".hermes/" + path[len(PROFILE_HOME):]
    if twin not in official["files"]:
        return False
    if path.endswith(".json") and (path not in fork["keys"] or twin not in official["keys"]):
        return False  # a copy the capture could not parse (or skipped) was not compared: no exception
    if any(line.startswith(path + ": ") for line in fork.get("unreadable", [])):
        return False  # one profile's copy parsed, another's did not (profiles share one normalised name)
    return set(fork["keys"].get(path, [])) <= set(official["keys"].get(twin, []))


def state_entry(path: str) -> str:
    """The top-level state entry a path belongs to: .hermes/X, .hermes/profiles/NAME/X, or A/B."""
    parts = path.split("/")
    if parts[:2] == [".hermes", "profiles"] and len(parts) > 3:
        return "/".join(parts[:4])
    return "/".join(parts[:2])


def shapediff(args) -> int:
    fork, official = (json.loads(Path(p).read_text()) for p in (args.fork, args.official))
    lines: list[str] = []
    say = lines.append

    official_entries = {state_entry(p) for p in official["files"]}
    per_home: dict = {}  # an excepted profile copy -> official's default-home file it is compared with
    for path in sorted(set(fork["files"]) - set(official["files"])):
        entry = state_entry(path)
        if entry not in official_entries and official_writes_per_home(path, fork, official):
            per_home[path] = ".hermes/" + path[len(PROFILE_HOME):]
            say(f"NOTE: {path}: official wrote the same file in its default home, not yet in a profile")
        elif entry not in official_entries:
            say(f"FAIL: top-level state entry only the fork writes: {entry} (file {path})")
        else:
            say(f"REVIEW: fork also creates {path}")
    for path in sorted(set(official["files"]) - set(fork["files"])):
        say(f"NOTE: only official creates {path}")

    for name in sorted(set(fork["sqlite"]) | set(official["sqlite"])):
        a, b = fork["sqlite"].get(name), official["sqlite"].get(name)
        if a is None or b is None:
            continue  # the file itself is reported above
        for label in sorted(set(a["versions"]) | set(b["versions"])):
            if a["versions"].get(label) != b["versions"].get(label):
                say(f"FAIL: {name}: {label}: fork {a['versions'].get(label)!r}, official {b['versions'].get(label)!r}")
        for obj in sorted(set(a["objects"]) | set(b["objects"])):
            x, y = a["objects"].get(obj), b["objects"].get(obj)
            if x is None or y is None:
                say(f"FAIL: {name}: {obj} exists only in the {'official' if x is None else 'fork'} home")
            elif x != y and (obj.split()[0] != "table"
                             or a["columns"].get(obj.split(" ", 1)[1]) == b["columns"].get(obj.split(" ", 1)[1])):
                # (a table whose columns differ is reported column by column below)
                say(f"FAIL: {name}: {obj} is defined differently: fork [{x['sql']}] official [{y['sql']}]")
        for table in sorted(set(a["columns"]) & set(b["columns"])):
            x, y = a["columns"][table], b["columns"][table]
            for column in sorted(set(x) | set(y)):
                if column not in x or column not in y:
                    say(f"FAIL: {name}: column {table}.{column} exists only in the {'official' if column not in x else 'fork'} home")
                elif x[column] != y[column]:
                    say(f"FAIL: {name}: column {table}.{column} differs: fork [{x[column]}] official [{y[column]}]")
        for where in sorted(set(a["json"]) | set(b["json"])):
            x, y = set(a["json"].get(where, [])), set(b["json"].get(where, []))
            for path in sorted(x - y):
                say(f"REVIEW: fork also writes {name}:{where}:{path}")
            for path in sorted(y - x):
                say(f"NOTE: only official writes {name}:{where}:{path}")
        for where in sorted(set(a["enums"]) | set(b["enums"])):
            x, y = set(a["enums"].get(where, [])), set(b["enums"].get(where, []))
            for value in sorted(x - y):
                say(f"REVIEW: fork stores {name}:{where} = {value!r}, a value official never stored in this run")
            for value in sorted(y - x):
                say(f"NOTE: only official stores {name}:{where} = {value!r}")

    for label in sorted(set(fork["versions"]) & set(official["versions"])):
        if fork["versions"][label] != official["versions"][label]:
            say(f"FAIL: version {label}: fork {fork['versions'][label]!r}, official {official['versions'][label]!r}")
    for name in sorted(set(fork["keys"]) | set(official["keys"])):
        x, y = set(fork["keys"].get(name, [])), set(official["keys"].get(name, []))
        if name not in fork["keys"] or name not in official["keys"]:
            continue  # the file itself is reported above
        for path in sorted(x - y):
            say(f"REVIEW: fork also writes {name}:{path}")
        for path in sorted(y - x):
            say(f"NOTE: only official writes {name}:{path}")
    for where in sorted(set(fork["enums"]) | set(official["enums"])):
        x, y = set(fork["enums"].get(where, [])), set(official["enums"].get(where, []))
        for path, twin in per_home.items():
            if where.startswith(path + ":"):
                # Official has no profile copy to compare with in this run: its default-home copy of the
                # same file is the reference, as for the keys. A value that one lacks is still a REVIEW.
                y = set(official["enums"].get(twin + where[len(path):], []))
        for value in sorted(x - y):
            say(f"REVIEW: fork stores {where} = {value!r}, a value official never stored in this run")
        for value in sorted(y - x):
            say(f"NOTE: only official stores {where} = {value!r}")
    for side, data in (("fork", fork), ("official", official)):
        for line in data.get("unreadable", []):
            say(f"NOTE: could not read in the {side} home: {line}")

    fails = sum(line.startswith("FAIL") for line in lines)
    reviews = sum(line.startswith("REVIEW") for line in lines)
    print("\n".join(lines) if lines else "no differences")
    tables = sum(len(db["columns"]) for db in fork["sqlite"].values())
    print(f"shape compared: {len(fork['files'])} file name(s), {len(fork['sqlite'])} SQLite file(s) with {tables} table(s), "
          f"{len(fork['keys'])} JSON/YAML file(s): {fails} FAIL, {reviews} REVIEW, {len(lines) - fails - reviews} NOTE")
    # 1: a rule-1 failure. 2: no failure, but values or keys only the fork writes, which a person
    # must read and accept (run.sh asks for HQ_REHEARSE_ACCEPT_REVIEW) before this counts as a pass.
    return 1 if fails else 3 if reviews else 0   # not 2: argparse exits 2 on a usage error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect"); p.add_argument("--out", required=True); p.add_argument("--profiles", default="default")
    p.add_argument("--skill", default=""); p.set_defaults(fn=collect)
    p = sub.add_parser("compare"); p.add_argument("before"); p.add_argument("after")
    p.add_argument("--grown", action="append"); p.add_argument("--new", action="append"); p.set_defaults(fn=compare)
    p = sub.add_parser("sent"); p.add_argument("--log", required=True); p.add_argument("--report", required=True)
    p.add_argument("--profile", default="default"); p.add_argument("--session", required=True)
    p.add_argument("--text", required=True); p.set_defaults(fn=sent)
    p = sub.add_parser("shape"); p.add_argument("--home", required=True); p.add_argument("--out", required=True); p.set_defaults(fn=shape)
    p = sub.add_parser("shapediff"); p.add_argument("fork"); p.add_argument("official"); p.set_defaults(fn=shapediff)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
