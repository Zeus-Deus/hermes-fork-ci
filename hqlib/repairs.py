"""Repairs the owner approved: Luigi's pull requests in the repairs repository that the owner merged.

Luigi (the repair agent) answers a signed incident with a one-commit pull request whose parent is
the repair base this controller published. The owner's merge is the approval. The gate then uses
that commit in place of the patch it repairs, but only where it fits exactly: same patch name,
sources and test claim, the parent's tree equal to the tree the replay has reached just before
that patch, and no file the original patch did not touch. Anything else is ignored, so a stale or
unrelated pull request can never change a candidate. Pull request text is read for one fixed
marker only (Luigi's own template), never for instructions.
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import hosted, queue
from .core import Stop

REPAIRS, REPAIRS_ID = 'Zeus-Deus/hermes-fork-repairs', 1483946395
REPAIRS_URL = f'https://github.com/{REPAIRS}.git'
CI_ID = 1481063189
LUIGI_BOT = 364977143     # luigi-fixer[bot]
OWNER = 100132710
# The last line of every pull request Luigi opens: <!-- luigi:<issues repo id>#<issue>:pr -->
PR_MARKER = re.compile(rf'<!-- luigi:{CI_ID}#([1-9][0-9]{{0,9}}):pr -->')


@dataclass
class Repair:
    number: int
    sha: str
    merged_at: str
    issue: int | None
    parent_tree: str = ''
    tree: str = ''
    slug: str = ''
    sources: tuple = ()
    test: str = ''
    files: tuple = ()
    message: str = ''
    author: tuple = ()
    diff: Path | None = None


def issue_of(body) -> int | None:
    lines = (body or '').rstrip().splitlines()
    m = PR_MARKER.fullmatch(lines[-1].strip()) if lines else None
    return int(m[1]) if m else None


def approved(limit=30) -> list[Repair]:
    """Merged pull requests by Luigi in the repairs repository, merged by the owner, newest first."""
    out = []
    for row in hosted.api(f'repos/{REPAIRS}/pulls?state=closed&sort=updated&direction=desc&per_page={int(limit)}'):
        if (not row.get('merged_at') or (row.get('user') or {}).get('id') != LUIGI_BOT
                or row['base']['repo']['id'] != REPAIRS_ID or (row['head'].get('repo') or {}).get('id') != REPAIRS_ID):
            continue
        pr = hosted.api(f'repos/{REPAIRS}/pulls/{int(row["number"])}')
        sha = pr['head']['sha']
        if (pr.get('merged') is not True or (pr.get('merged_by') or {}).get('id') != OWNER
                or pr['user']['id'] != LUIGI_BOT or not hosted.SHA.fullmatch(sha or '')):
            continue
        out.append(Repair(int(pr['number']), sha, pr['merged_at'], issue_of(pr.get('body'))))
    return sorted(out, key=lambda r: r.merged_at, reverse=True)


def load(git, found: list[Repair], scratch: Path) -> dict:
    """Fetch each approved commit (and its parent) and describe it: {(slug, parent tree): Repair}."""
    table = {}
    for fix in found:
        if not git.ok('fetch', '-q', '--no-tags', '--depth=2', REPAIRS_URL, fix.sha):
            raise Stop(f'approved repair {REPAIRS}#{fix.number} could not be fetched')
        parents = git('rev-list', '--parents', '-n1', fix.sha).split()[1:]
        if len(parents) != 1:
            continue                                   # Luigi writes exactly one commit on the base
        fmt = '%an%x00%ae%x00%aI%x00%B'
        name, email, date, message = git('show', '-s', f'--format={fmt}', fix.sha).split('\0', 3)
        said = queue.parse(fix.sha, f'{name} <{email}>', '', message)
        if not said.slug:
            continue
        fix.parent_tree, fix.tree = git('rev-parse', parents[0] + '^{tree}'), git('rev-parse', fix.sha + '^{tree}')
        fix.slug, fix.sources, fix.test = said.slug, tuple(said.sources), said.test
        fix.files = tuple(queue.changed_files(git, parents[0], fix.sha))
        fix.message, fix.author = message, (name, email, date)
        fix.diff = scratch / f'{fix.sha}.diff'
        fix.diff.write_text(git('diff', '--binary', '--no-renames', '--full-index', parents[0], fix.sha) + '\n')
        table.setdefault((fix.slug, fix.parent_tree), fix)     # newest merge wins
    return table


def find(table: dict, git, patch):
    return table.get((patch.slug, git('rev-parse', 'HEAD^{tree}'))) if table else None


def apply(git, patch, fix: Repair) -> None:
    """Replace `patch` by the approved repair on top of HEAD, whose tree is the repair's parent tree."""
    owned = set(queue.changed_files(git, patch.sha + '^', patch.sha))
    if not fix.files or not set(fix.files) <= owned:
        raise Stop(f'{patch.slug}: approved repair {REPAIRS}#{fix.number} touches files the patch never did')
    if (fix.slug, fix.sources, fix.test) != (patch.slug, tuple(patch.sources), patch.test):
        raise Stop(f'{patch.slug}: approved repair changes the patch identity')
    git('apply', '--index', '--binary', str(fix.diff))
    if git('write-tree') != fix.tree:
        raise Stop(f'{patch.slug}: approved repair tree mismatch')
    name, email, date = fix.author
    env = {'GIT_AUTHOR_NAME': name, 'GIT_AUTHOR_EMAIL': email, 'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date}
    with tempfile.NamedTemporaryFile('w', suffix='.msg') as msg:
        msg.write(fix.message)
        msg.flush()
        git('commit', '-q', '--no-verify', '--allow-empty-message', '-F', msg.name, env=env)
    said = queue.patches(git, 'HEAD~1', 'HEAD')[0]
    if (said.slug, said.sources, said.test) != (patch.slug, patch.sources, patch.test):
        raise Stop(f'{patch.slug}: approved repair changes the patch identity')
    if git('rev-parse', 'HEAD^{tree}') != fix.tree:
        raise Stop(f'{patch.slug}: invalid repaired commit')
    print(f'Approved repair: {patch.slug} from {REPAIRS}#{fix.number} (merged by the owner), commit {fix.sha}')


def incident_issue(number: int, base_tag: str, build: str) -> bool:
    """Whether issue `number` of the controller is the gate's incident for this release pair."""
    issue = hosted.api(f'repos/Zeus-Deus/hermes-fork-ci/issues/{int(number)}')
    marker = f'<!-- shadow-incident:latest/{base_tag}/{build} -->\n'
    return issue['user']['id'] == 41898282 and (issue.get('body') or '').startswith(marker)
