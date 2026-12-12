"""Read-only verification of a hosted shadow gate run; never execute its artifacts.

Two kinds of run count as a release receipt:

- the one owner-reviewed cold run pinned below (`hq release --ci-run`), and
- for the automatic publisher only, the first attempt of the gate at the exact controller revision
  the publisher itself runs from. What that run tested is read from its own evidence, checked for
  internal consistency, and only then compared with what the caller is about to publish. That is
  a `latest` gate, or an `add` gate (patches added to the published build, hqlib/add_gate.py)
  that only the owner dispatched and that hands itself to nobody.
"""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
import re
import subprocess
from zipfile import BadZipFile, ZipFile
import zlib

from .core import EXIT_GATE, Stop

REPO = 'Zeus-Deus/hermes-fork-ci'
REPO_ID = 1481063189
WORKFLOW_ID = 438631433
SHADOW_SHA = 'c8b23884273e667506ce1bb1b5ce123bcc412698'  # Not the current tools tip.
RUN_ID = 47010082343
ATTEMPT = 1  # A rerun is a different execution even though GitHub reuses the run ID.
TIP = 'a7d044aa4ab4ff723befb810a5f9afb1adc71329'
BASE = 'a6d60eda2aa6d0bf59189a79647ca8e35600a141'
BASE_TAG = 'v0.23.6'
URL = f'https://github.com/{REPO}/actions/runs/{RUN_ID}'
ROOT = f'actions/runs/{RUN_ID}'
SHARDS = range(1, 13)
REQUIRED = {'prepare', 'verdict', *(f'tests ({i})' for i in SHARDS),
            *(f'tests ({lane})' for lane in ('apps/desktop', 'ui-tui', 'web', 'patch')),
            *(f'rehearsals ({case})' for case in ('no-record', 'lc-c-cli', 'official-to-fork',
                                                  'fork-then-official,official-base'))}
SHA = re.compile(r'[0-9a-f]{40}')
DISPATCHERS = (100132710, 41898282)  # the owner; github-actions[bot] (the scheduled poll)
# The poll's dispatch: official tag and tag object, then the published build it replays and its tag object.
TITLE = re.compile(r'Shadow latest (v(?:0|[1-9]\d{0,2})\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))/([0-9a-f]{40})'
                   r'/(v0\.0\.[1-9]\d*)/([0-9a-f]{40})')
# The owner's add gate takes the same pin: the official release it stays on, and the build it adds to.
ADD_TITLE = re.compile('Shadow add ' + TITLE.pattern.removeprefix('Shadow latest '))
OWNER = DISPATCHERS[0]


def _require(ok, message):
    if not ok:
        raise Stop('hosted verdict: ' + message, EXIT_GATE)


def _get(path):
    try:
        return subprocess.run(['gh', 'api', '--hostname', 'github.com', f'repos/{REPO}/{path}'],
                              capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise Stop(f'hosted verdict: cannot fetch {path}', EXIT_GATE) from exc


def _root(pin):
    return f"actions/runs/{pin['run_id']}"


def _run(pin):
    run = json.loads(_get(_root(pin)))
    for key, expected in {'id': pin['run_id'], 'run_attempt': pin['attempt'], 'workflow_id': WORKFLOW_ID,
                          'path': '.github/workflows/shadow.yml', 'event': 'workflow_dispatch',
                          'head_sha': pin['sha'], 'head_branch': 'tools',
                          'html_url': f"https://github.com/{REPO}/actions/runs/{pin['run_id']}",
                          'status': 'completed', 'conclusion': 'success'}.items():
        _require(run.get(key) == expected, 'wrong run ' + key)
    for key in ('repository', 'head_repository'):
        _require(run[key]['full_name'] == REPO and run[key]['id'] == REPO_ID, 'wrong repository')
    if not pin['automatic']:
        return None
    for key in ('actor', 'triggering_actor'):
        _require(run[key]['id'] in DISPATCHERS, 'untrusted dispatcher')
    title = TITLE.fullmatch(run['display_title'])
    added = ADD_TITLE.fullmatch(run['display_title'])
    _require(title or added and all(run[key]['id'] == OWNER for key in ('actor', 'triggering_actor')),
             'not a gate for the latest official release')
    pin['mode'] = 'latest' if title else 'add'
    return dict(zip(('base_tag', 'base_object', 'build', 'seed_object'), (title or added).groups()))


def _rows(pin, path, key):
    # The pinned workflow fits one page; do not silently verify a partial response.
    page = json.loads(_get(f'{_root(pin)}/{path}?per_page=100'))
    rows = page[key]
    _require(isinstance(rows, list) and len(rows) == page['total_count'], 'incomplete ' + key)
    return rows


def _jobs(pin):
    jobs = _rows(pin, f"attempts/{pin['attempt']}/jobs", 'jobs')
    # A green gate skips its failure jobs. The alert job exists since the automatic flow, the receipt job
    # (repair request for Luigi) since the CI lane; the pinned run predates both. An automatic gate also
    # handed its run to the publisher (`handoff`) and so had nothing to report (`handoff-alert`).
    idle = {'incident', 'alert', 'receipt', 'handoff-alert'} if pin['automatic'] else {'incident'}
    done = REQUIRED | ({'handoff'} if pin['automatic'] else set())
    if pin.get('mode') == 'add':
        # The owner's gate: no handoff, no alert, no issue, no repair request, whatever the outcome.
        idle, done = idle | {'handoff'}, REQUIRED
    _require(Counter(j['name'] for j in jobs) == Counter(done | idle), 'missing, duplicate or unexpected job')
    for job in jobs:
        name = job['name']
        _require(job['run_id'] == pin['run_id'] and job['run_attempt'] == pin['attempt']
                 and job['head_sha'] == pin['sha'] and job['head_branch'] == 'tools', 'stale job: ' + name)
        _require(job['status'] == 'completed' and job['conclusion'] == (
            'skipped' if name in idle else 'success'), 'unexpected job result: ' + name)
        if name == 'verdict':
            for step in ('Run python3 -m hqlib.hosted union "$TIP"', 'Require each named job and matrix leg'):
                _require([(s['status'], s['conclusion']) for s in job['steps'] if s['name'] == step]
                         == [('completed', 'success')], 'missing or unsuccessful verdict step: ' + step)


def _archive(pin, row, members):
    origin = row['workflow_run']
    _require(origin['id'] == pin['run_id'] and origin['head_sha'] == pin['sha'] and origin['head_branch'] == 'tools'
             and origin['repository_id'] == origin['head_repository_id'] == REPO_ID, 'stale artifact')
    _require(row['expired'] is False and type(row['id']) is int and row['id'] > 0
             and 0 < row['size_in_bytes'] <= 2_000_000, 'unavailable or oversized artifact')
    data = _get(f"actions/artifacts/{row['id']}/zip")
    _require(len(data) == row['size_in_bytes'] and 'sha256:' + sha256(data).hexdigest() == row['digest'],
             'artifact digest or size mismatch')
    with ZipFile(BytesIO(data)) as archive:
        _require(Counter(archive.namelist()) == Counter(members), 'unexpected archive members')
        _require(all(0 < info.file_size <= 2_000_000 for info in archive.infolist()), 'invalid member size')
        return {name: archive.read(name) for name in members}


def _files(value):
    _require(isinstance(value, list) and value and all(isinstance(p, str) and p for p in value),
             'missing or malformed test file list')
    return value


def _evidence(pin, dispatched):
    attempt = pin['attempt']
    rows = _rows(pin, 'artifacts', 'artifacts')
    expected = [f'incident-{attempt}', f'candidate-{attempt}', *(f'shard-{attempt}-{i}' for i in SHARDS)]
    _require(Counter(row['name'] for row in rows) == Counter(expected), 'wrong attempt or missing artifacts')
    artifacts = {row['name']: row for row in rows}
    facts = json.loads(_archive(pin, artifacts[expected[0]], ['incident.json'])['incident.json'])
    if dispatched is not None:
        # An automatic run names its own candidate. It must be the one its dispatch asked for.
        _require(all(facts[key] == value for key, value in dispatched.items()), 'prepared another release')
        _require(all(isinstance(facts[key], str) and SHA.fullmatch(facts[key]) for key in ('tip', 'base')),
                 'malformed prepared candidate')
        _require(facts['tip'] != facts['base'], 'empty candidate')
        for key in ('tip', 'base'):
            pin[key] = facts[key] if pin[key] is None else pin[key]
        pin['base_tag'] = dispatched['base_tag']
    _require((facts['tip'], facts['base'], facts['base_tag']) == (pin['tip'], pin['base'], pin['base_tag']),
             'wrong prepared candidate')
    candidate = _archive(pin, artifacts[expected[1]], ['manifest.json', 'candidate.bundle'])
    # The pinned prepare job writes one prerequisite and one candidate ref. Read only the header.
    header, separator, pack = candidate['candidate.bundle'].partition(b'\n\n')
    _require(separator and pack.startswith(b'PACK') and re.fullmatch(
        rb'# v2 git bundle\n-' + pin['base'].encode() + rb' [^\n]*\n' + pin['tip'].encode() + rb' refs/heads/candidate',
        header), 'bundle does not advertise the requested tip and base')
    manifest = _files(json.loads(candidate['manifest.json']))
    _require(len(set(manifest)) == len(manifest), 'duplicate candidate manifest entry')
    completed = Counter()
    for i in SHARDS:
        member = f'shard-{i}.json'
        report = json.loads(_archive(pin, artifacts[f'shard-{attempt}-{i}'], [member])[member])
        _require(type(report['slice']) is int and report['slice'] == i and report['tip'] == pin['tip'], 'stale shard')
        completed.update(_files(report['files']))
    _require(completed == Counter(manifest), 'shard union differs from candidate manifest')
    return len(manifest), candidate['candidate.bundle']


def _verify(run_id, tip, base_sha, controller):
    if controller is None:
        _require(run_id in (RUN_ID, str(RUN_ID)) and type(run_id) in (str, int), 'unapproved run ID')
        _require((tip, base_sha) == (TIP, BASE), 'unapproved tip or base SHA')
        pin = dict(run_id=RUN_ID, attempt=ATTEMPT, sha=SHADOW_SHA, tip=TIP, base=BASE, base_tag=BASE_TAG, automatic=False)
    else:
        _require(type(run_id) in (str, int) and re.fullmatch(r'[1-9][0-9]{0,18}', str(run_id)), 'malformed run ID')
        _require(isinstance(controller, str) and SHA.fullmatch(controller), 'malformed controller revision')
        _require(all(value is None or isinstance(value, str) and SHA.fullmatch(value) for value in (tip, base_sha)),
                 'malformed tip or base SHA')
        pin = dict(run_id=int(run_id), attempt=1, sha=controller, tip=tip, base=base_sha, base_tag=None, automatic=True)
    try:
        dispatched = _run(pin)
        _jobs(pin)
        count, bundle = _evidence(pin, dispatched)
        _run(pin)  # A rerun could have started while fetching reports.
    except (ValueError, KeyError, TypeError, AttributeError, BadZipFile, RuntimeError, EOFError,
            RecursionError, zlib.error, NotImplementedError) as exc:
        raise Stop('hosted verdict: malformed remote evidence', EXIT_GATE) from exc
    verdict = {'url': f"https://github.com/{REPO}/actions/runs/{pin['run_id']}", 'run_id': pin['run_id'],
               'run_attempt': pin['attempt'], 'repository': REPO, 'workflow_sha': pin['sha'], 'tip': pin['tip'],
               'base_sha': pin['base'], 'base_tag': pin['base_tag'], 'required_jobs': sorted(REQUIRED),
               'shards': len(SHARDS), 'python_files': count}
    if dispatched is not None:
        verdict.update(build=dispatched['build'], base_object=dispatched['base_object'],
                       seed_object=dispatched['seed_object'])
        if pin['mode'] == 'add':
            verdict['mode'] = 'add'
    return verdict, bundle


def verify_verdict(run_id, tip, base_sha, controller=None):
    """Return JSON-ready evidence for the approved execution, or raise Stop(EXIT_GATE).

    `controller` is given only by the automatic publisher: the revision it runs from."""
    return _verify(run_id, tip, base_sha, controller)[0]


def candidate(run_id, controller):
    """(evidence, bundle bytes) of an automatic gate run. The bundle is the publisher's only source
    of the candidate commits; its header was checked against the tip every shard reported."""
    _require(controller is not None, 'a candidate bundle is taken from an automatic gate only')
    return _verify(run_id, None, None, controller)
