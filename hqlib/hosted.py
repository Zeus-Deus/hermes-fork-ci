"""Read-only shadow controller. All application execution belongs on disposable hosted runners."""
from __future__ import annotations

import collections
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile

from . import add_gate, evidence, lab, ops, queue, repairs
from .core import BUILD_TAG, STABLE_TAG, Git, Stop, load_config

SLICES = 12
FIXTURE = ('v0.23.5', 'bdd68e2233fe0c62552221558be6aab7b72f1e71',
           'v0.0.2', '2ed6126a2bf2131e26cce9c31a2e7f6dc4635144')
SHA = re.compile('[0-9a-f]{40}')
COMPLETE = re.compile(r'^\[[ 0-9.]+% .*?\] [✓✗] (\S+\.py) \(')
# pytest explains an assertion with object reprs (`<function f at 0x7f...>`); the address differs in every
# process, so the same failure on bare official would never compare equal with it left in.
ADDRESS = re.compile(r'\b0x[0-9a-f]+\b')
# The runner's own folder for one attempt at one file (`r-` and eight random characters), new on every run.
ATTEMPT = re.compile(r'(/var/tmp/hermes-pytest-\d+/r-)[a-z0-9_]{8}(?=/)')


def failure_line(line):
    """One failure line without what differs on every run. Everything else in it still has to match."""
    return ATTEMPT.sub(r'\1', ADDRESS.sub('0x', line.strip()))


def api(path):
    return json.loads(sp.check_output(['gh', 'api', path]))


def stable(repo, endpoint, pattern):
    release = api(f'repos/{repo}/releases/{endpoint}')
    tag = release['tag_name']
    if release['draft'] or release['prerelease'] or not pattern.fullmatch(tag):
        raise ValueError('not a published stable release')
    return tag


def tag_pin(repo, tag):
    obj = api(f'repos/{repo}/git/ref/tags/{tag}')['object']
    if obj['type'] not in ('tag', 'commit') or not SHA.fullmatch(obj['sha']):
        raise ValueError('invalid tag reference')
    return obj['sha']


def outputs(**values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for name, value in values.items():
            if not re.fullmatch(r'[a-zA-Z0-9._/-]+', str(value)):
                raise ValueError('invalid output')
            print(f'{name}={value}', file=out)


def manifest(git, tip):
    # Independent of the candidate's discovery code. A changed discovery contract must fail closed.
    return sorted(p for p in git('ls-tree', '-r', '--name-only', tip, '--', 'tests').splitlines()
                  if Path(p).match('test_*.py') and not {'docker', 'e2e', 'integration'}.intersection(Path(p).parts))


# A published patch that must not be replayed onto one exact official release, with the reason the
# gate prints. Keyed by (official base commit, published build commit, patch commit): nothing else retires.
RETIRED = {
    # v1.0.3 distinguishes needs_user from a hard block. Do not revive the latter on any reply.
    # Only the exact goals-resume-blocked commit from v0.0.6 on this official base.
    ('0d1146454c1f98757ec420f14ab480c29dc8367e', 'fb026abff611e005822120608fca049a4da2ca0c',
     '5798b7f16d84551286c47b290403cb8182f7a554'): 'use the official needs_user flow',
    # v1.0.6 ships Persistent reasoning itself (a stored level with a durable, append-only turn ledger,
    # model-picker rows and a choice before the first message). relay-persistent-mode is narrowed onto
    # that machinery by its reviewed replay; these three follow-ups of the old switch from v0.0.14 would
    # run a second implementation beside it.
    ('bfc3c81caa2837c53baa6930c3c9a458b1c0acc0', '45bd20e8b3263f3425668ab3452dade275a163ed',
     '93737cd6af2aa2c2188527e1d644ec274545f8be'): 'the official turn ledger replays Persistent items append-only',
    ('bfc3c81caa2837c53baa6930c3c9a458b1c0acc0', '45bd20e8b3263f3425668ab3452dade275a163ed',
     '8b6566003816acd8d4a893d57acae1d5c876f06a'): 'the official model picker offers Persistent on every row that supports it',
    ('bfc3c81caa2837c53baa6930c3c9a458b1c0acc0', '45bd20e8b3263f3425668ab3452dade275a163ed',
     '340a797c07292c1cba327aaeddcd46f0dce98a0e'): 'the official level is chosen before the first message',
    # v1.1.2 merged these four Persistent fixes itself and closed two gaps on top of them. relay-persistent-mode
    # and relay-persistent-catalog stay: official does not offer the level on a custom endpoint.
    ('d8778557d325ba4ad5c7da02ec9717c7e7b72e66', 'c1def060b9024535d38b31a796a7678b2b2dfff9',
     'c139af34cfe883a14ce27d176606efb4c07bfbdb'): 'official turns Persistent off when the endpoint refuses it',
    ('d8778557d325ba4ad5c7da02ec9717c7e7b72e66', 'c1def060b9024535d38b31a796a7678b2b2dfff9',
     '4feee8ca9d12cda02dfdd3ae191d8964d234b695'): 'official names the clock tool only when the request has it',
    ('d8778557d325ba4ad5c7da02ec9717c7e7b72e66', 'c1def060b9024535d38b31a796a7678b2b2dfff9',
     '81937069d841f75b512440ac3e314a023301fec8'): 'official keeps side requests out of Persistent',
    ('d8778557d325ba4ad5c7da02ec9717c7e7b72e66', 'c1def060b9024535d38b31a796a7678b2b2dfff9',
     '58438d751a9944c04f41737d53d08b42f18dc1b5'): 'official sends the ordinary effort where Persistent is not offered',
    # v1.1.3 does the work of these patches itself.
    ('2973acab88a1580343b65a9811748f0c3e14840f', '7c9cee81aa86ecc823d7f1d9a55830ac9f09da27',
     '79ca204a3f4a663ae1b252b09f2b9e5b53a2e594'): 'official opens the task list folded on the running task',
}


def retired(base: str, build_commit: str, patch_sha: str) -> str | None:
    """The reason this exact patch of this exact published build is not replayed onto this exact base."""
    return RETIRED.get((base, build_commit, patch_sha))


def replay_pick(git, cfg, base, patch):
    # A reviewed conflict resolution is data, never a submission branch or a new test exemption.
    # Make the replay reproducible while preserving the original author and source trailers.
    git = Git(git.cwd, env={'GIT_COMMITTER_DATE': git('show', '-s', '--format=%aI', patch.sha)})
    folder = Path(__file__).resolve().parents[1] / 'ci' / 'replay' / base
    index = folder / 'trees.json'
    row = json.loads(index.read_text()).get(patch.sha) if index.exists() else None
    try:
        status = ops.pick(git, cfg, patch.sha, patch.slug, None)
    except Stop:
        files = ops.unmerged(git)
        if not files or not row or git('rev-parse', 'CHERRY_PICK_HEAD') != patch.sha:
            raise
        git('checkout', '--conflict=merge', '--', *files)
        git('add', '--', *files)
        finish = ('-c', 'core.editor=true', 'cherry-pick', '--continue')
    else:
        if status != 'ok' or not row:
            return status
        finish = ('commit', '--amend', '--no-edit')
    if git('write-tree') != row[0]:
        raise Stop(f'{patch.slug}: replay preimage changed')
    # No fuzzy merge: the digest of the entire index was checked above, not just hunk context.
    git('apply', '--index', '--unidiff-zero', str(folder / (patch.sha + '.diff')))
    if git('write-tree') != row[1]:
        raise Stop(f'{patch.slug}: resolution tree mismatch')
    git(*finish)
    # A narrowed patch says what it still does. Its name, sources and test claim stay the seed's.
    message = folder / (patch.sha + '.message')
    if message.exists():
        git('commit', '--amend', '-q', '-F', str(message))
        said = queue.patches(git, 'HEAD~1', 'HEAD')[0]
        if (said.slug, said.sources, said.test) != (patch.slug, patch.sources, patch.test):
            raise Stop(f'{patch.slug}: reworded message changes the patch identity')
    if git('rev-parse', 'HEAD^{tree}') != row[1] or git('rev-parse', 'HEAD~1^{tree}') == row[1]:
        raise Stop(f'{patch.slug}: invalid resolved commit')
    return 'ok'


# Old and narrowed queue tips. The old tips authenticate all phase-1b conflict
# resolutions before replacing one commit; the new tips bind the resulting chain.
FLEET_TIPS = {
    '7e78d381d1ad8f693c545f4b023918d753b79a71': 'e1609590eea440ee5c5dd7d3bcffe63d9c257687',
    '6551e28feeefe1c373bf66d75997104e7a13babb': 'a7d044aa4ab4ff723befb810a5f9afb1adc71329',
}


def adapt_queue(git, base):
    previous = git('rev-parse', 'HEAD')
    if previous not in FLEET_TIPS:
        raise Stop('unreviewed queue for the narrowed fleet patch')
    folder = Path(__file__).resolve().parents[1] / 'ci/replay'
    repairs = {p.stem: p for p in (folder / 'v0.23.6-ports').glob('*.diff')} if base == 'a6d60eda2aa6d0bf59189a79647ca8e35600a141' else {}
    git('checkout', '-q', '--detach', base)
    for patch in queue.patches(git, base, previous):
        if patch.slug == 'desktop-fleet-rail-local-gateway':
            git('am', '--committer-date-is-author-date', str(folder / 'fleet-rail.patch'))
            continue
        env = {'GIT_COMMITTER_DATE': git('show', '-s', '--format=%aI', patch.sha)}
        git('cherry-pick', patch.sha, env=env)
        if delta := repairs.pop(patch.slug, None):
            git('apply', '--index', str(delta))
            git('commit', '--amend', '--no-edit', env=env)
    if repairs or git('rev-parse', 'HEAD') != FLEET_TIPS[previous]:
        raise Stop('adapted queue does not match the reviewed candidate')


def prepare(mode):
    cfg = load_config()
    if mode not in ('fixture', 'broken', 'latest', 'add'):
        raise ValueError('unknown mode')
    fixture = mode not in ('latest', 'add')
    base_tag = stable(cfg.upstream, 'tags/' + FIXTURE[0] if fixture else 'latest', STABLE_TAG)
    build = stable(cfg.dist, 'tags/' + FIXTURE[2] if fixture else 'latest', BUILD_TAG)
    obj, seed = tag_pin(cfg.upstream, base_tag), tag_pin(cfg.dist, build)
    pin = os.environ.get('POLL_PIN')
    if mode == 'add' and not pin:
        raise ValueError('an add gate names the releases it was dispatched for')
    if pin and pin != '/'.join((base_tag, obj, build, seed)):
        raise ValueError('release changed after dispatch')
    if fixture and (base_tag, obj, build, seed) != FIXTURE:
        raise ValueError('fixture refs moved')
    outputs(base_tag=base_tag, base_object=obj, seed_object=seed, build=build)
    src = Path('source').resolve()
    src.mkdir(); git = Git(src)
    git('init', '-q'); git('config', 'user.name', cfg.name); git('config', 'user.email', cfg.email)
    # Many small shallow tag fetches below: background auto-maintenance would rewrite .git/shallow
    # under the next fetch ("shallow file has changed since we read it").
    git('config', 'maintenance.auto', 'false'); git('config', 'gc.auto', '0')
    dist = f'https://github.com/{cfg.dist}.git'
    git('fetch', '-q', '--no-tags', '--depth=256', dist, f'refs/tags/{build}:refs/tags/{build}')
    # Only mirrored official tags are eligible as the source queue base.
    tags = git('ls-remote', '--tags', '--refs', dist).splitlines()
    for row in tags:
        dist_obj, ref = row.split(); tag = ref.removeprefix('refs/tags/')
        if STABLE_TAG.fullmatch(tag) and not BUILD_TAG.fullmatch(tag):
            if tag_pin(cfg.upstream, tag) != dist_obj:
                raise ValueError('mirrored upstream tag moved')
            git('fetch', '-q', '--no-tags', '--depth=1', dist, f'{ref}:{ref}')
    git('fetch', '-q', '--no-tags', '--depth=256', cfg.upstream_url, f'refs/tags/{base_tag}:refs/tags/{base_tag}')
    if (git('rev-parse', base_tag), git('rev-parse', build)) != (obj, seed):
        raise ValueError('refs changed during fetch')
    base = git('rev-parse', base_tag + '^{commit}'); outputs(base=base)
    old, patches = queue.load(git, build)
    if not patches or fixture and len(patches) != 33:
        raise ValueError('unexpected queue')
    if mode == 'add' and old != base_tag:
        raise Stop(f'{build} is built on {old}, not on the newest official release {base_tag}: dispatch mode latest')
    # The published seed is immutable. Rebuild its 33 commits only for the two
    # reviewed test-fixture repairs; the pinned tree excludes any runtime delta.
    repair_fixture = old == base_tag and (base_tag, obj, build, seed) == FIXTURE
    rebuild = old != base_tag or repair_fixture
    git('checkout', '-q', '--detach', base if rebuild else build)
    if rebuild:
        # Repairs the owner approved by merging Luigi's pull request replace the patch they repair,
        # where they fit the replay exactly (hqlib/repairs.py). Only for a real new official release.
        table = repairs.load(git, repairs.approved(), Path(tempfile.mkdtemp())) if mode == 'latest' else {}
        applied = []
        build_commit = git('rev-parse', build + '^{commit}')
        for patch in patches:
            if mode == 'latest' and (why := retired(base, build_commit, patch.sha)) is not None:
                print(f'Retired {patch.slug}: {why}')
                continue
            if fix := repairs.find(table, git, patch):
                repairs.apply(git, patch, fix); applied.append(str(fix.number)); continue
            try:
                if replay_pick(git, cfg, base, patch) != 'ok':
                    raise Stop('patch is empty on the new base')
            except Stop:
                source = patch.sources[0].split()[-1]
                last = git('rev-parse', 'HEAD')
                outputs(patch=patch.slug, patch_sha=patch.sha, last_pick=last,
                        source=source if SHA.fullmatch(source) else patch.sha,
                        file=(ops.unmerged(git) or ['queue'])[0], **({'repairs': '.'.join(applied)} if applied else {}))
                # The repair base for Luigi: the replay up to the patch that stopped it (receipt job).
                if last != base:
                    git('branch', '-f', 'repair-base', last)
                    git('bundle', 'create', str(Path('repair.bundle').resolve()), 'refs/heads/repair-base', '^' + base)
                raise
        if applied:
            outputs(repairs='.'.join(applied))
    if repair_fixture and git('rev-parse', 'HEAD^{tree}') != 'e08a6c23af9ac5237938d269107aa41b882f3ec9':
        raise Stop('repaired fixture tree changed')
    if any(p.sha == 'f12cef1ec9335289955a966ce7efb4784b106843' for p in patches):
        adapt_queue(git, base)
    if mode == 'add':
        # The owner's reviewed additions for exactly this build (hqlib/add_gate.py), nothing else.
        add_gate.replay(git, cfg, add_gate.DATA / seed, build, base, git('rev-parse', build + '^{commit}'))
    if mode == 'broken':
        path = 'persistence/sqlite/_schema_ddl.py'
        with (src/path).open('a') as out:
            out.write('\n# Disposable regression in a frozen file.\n')
        git('add', '--', path)
        parent = git('rev-parse', 'HEAD')
        git('commit', '-qm', queue.compose('Exercise the frozen storage gate', '', 'shadow-storage-regression',
                                           ['local ' + parent], 'none', 'intentional negative control'))
        outputs(patch='shadow-storage-regression', patch_sha=git('rev-parse', 'HEAD'), source=parent, file=path)
    tip = git('rev-parse', 'HEAD'); outputs(tip=tip)
    try:
        notes = lab.local_checks(git, cfg, base_tag, tip, queue.patches(git, base_tag, tip))
    except Stop:
        # The queue checks refused the replayed candidate. Keep it for the receipt job: when the
        # failure names its patch (the owner's negative control does), it is the repair base.
        git('branch', '-f', 'repair-base', tip)
        git('bundle', 'create', str(Path('repair.bundle').resolve()), 'refs/heads/repair-base', '^' + base)
        raise
    for note in notes:
        print('REVIEW:', note)
    git('branch', 'candidate', tip)
    git('bundle', 'create', str(Path('candidate.bundle').resolve()), 'refs/heads/candidate', '^' + base)
    files = manifest(git, tip)
    if not files:
        raise ValueError('empty discovery manifest')
    Path('manifest.json').write_text(json.dumps(files))


def require_jobs(jobs):
    wanted = ['prepare', *[f'tests ({i})' for i in [*range(1,SLICES+1), *queue.JS_ROOTS[:3], 'patch']],
              *[f'rehearsals ({s})' for s in ('fork-then-official,official-base','lc-c-cli','no-record','official-to-fork')]]
    for name in wanted:
        if [j['conclusion'] for j in jobs if j['name'] == name] != ['success']:
            raise ValueError('missing, duplicate or unsuccessful required job: '+name)


def verify_union(tip, expected, reports):
    if len(reports) != SLICES or {r['slice'] for r in reports} != set(range(1, SLICES+1)):
        raise ValueError('missing or duplicate shard')
    if any(r['tip'] != tip or not r['files'] for r in reports):
        raise ValueError('stale or empty shard')
    actual = collections.Counter(p for r in reports for p in r['files'])
    if not expected or len(set(expected)) != len(expected) or actual != collections.Counter(expected):
        raise ValueError('completed Python files differ from the candidate manifest')


def python_files(paths, slice_id=None, *, pooled=False):
    env = os.environ.copy(); env.pop('HERMES_TEST_PATHS', None); env.pop('HERMES_TEST_SLICE', None)
    env.pop('HERMES_TEST_POOLED', None)
    if pooled:
        env['HERMES_TEST_POOLED'] = '1'
    if slice_id:
        env['HERMES_TEST_SLICE'] = f'{slice_id}/{SLICES}'
    p = sp.run(['scripts/run_tests.sh', '-q', '-p', 'no:cacheprovider', '-p', 'shadow_temproot', *paths],
               env=env, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, errors='replace')
    reduced = sp.check_output(['bash', '-c', lab.PY_REPORT], input=p.stdout, text=True)
    failed = evidence.failures(p.returncode, reduced, suite=bool(slice_id))
    completed = [m[1] for l in p.stdout.split('=== Summary:', 1)[0].splitlines() if (m := COMPLETE.match(l))]
    journey = 'tests/gateway/test_journey_compress_restart_fifo.py'
    if journey in completed and journey not in failed:
        rows = [l for l in p.stdout.splitlines() if (m := COMPLETE.match(l)) and m[1] == journey]
        if len(rows) != 1 or not re.search(r'\(2✓, [0-9.]+s\)$', rows[0]) or re.search(
                r'^  ' + re.escape(journey) + r'\s', p.stdout.partition('=== Summary:')[2], re.M):
            raise ValueError('missing two first-attempt FIFO passes')
        print('FIFO witness:', rows[0].strip())
    if (len(completed) != len(set(completed)) or not set(failed) <= set(completed)
            or paths and set(completed) != set(paths)):
        raise ValueError('invalid Python completions')
    # The broad 'assert' bucket alone could waive a different regression in the same file.
    # Only use a stable pytest diagnostic as a bare-official waiver; anything else needs retries.
    signature = {}
    for block in re.split(r'^--- (\S+\.py) ---$', p.stdout.partition('=== Failure output ===')[2], flags=re.M)[1:][::2]:
        start = '--- '+block+' ---\n'
        body = p.stdout.rpartition(start)[2].split('\n--- ',1)[0].split('\n=== ',1)[0]
        signature[block] = sorted({failure_line(line) for line in body.splitlines() if re.match(r'^(FAILED |ERROR |E +\S)',line)})
    # Report source locations, never daemon logs or user-controlled assertion text.
    if failed and 'tests/gateway/test_journey_compress_restart_fifo.py' in failed:
        print('FIFO traceback source lines:', sorted(set(re.findall(
            r'tests/gateway/test_journey_compress_restart_fifo\.py:(\d+)\b', p.stdout))))
        print('FIFO diagnostic categories:', [label for label in ('automatic compression never published',
              'admission rows', 'AF_UNIX path too long', 'TimeoutError', 'ConnectionRefusedError',
              'ModuleNotFoundError', 'FileNotFoundError') if label in p.stdout])
    return {f:(kind, tuple(signature.get(f, []))) for f,kind in failed.items()}, completed


def switch(git, rev):
    git('checkout', '-q', '--detach', rev)
    if git('rev-parse', 'HEAD') != rev or not git.ok('diff', '--quiet', 'HEAD'):
        raise ValueError('checkout mismatch')


FLEET_TEST = 'src/app/chat/sidebar/profile-rail-fleet.test.tsx'


def fleet_marker_evidence(rows, candidate):
    assertions = [a for row in rows if Path(row['name']).as_posix().endswith('/' + FLEET_TEST)
                  for a in row['assertionResults'] if a['title'].startswith('renders the ')
                  and ' unreachable marker as ' in a['title']]
    if len(assertions) != 3:
        raise ValueError('missing fleet marker regression or controls')
    deferred = [a for a in assertions if 'local' in a['title'] and 'connect-on-demand' in a['title']]
    if len(deferred) != 1 or any(a['status'] != 'passed' for a in assertions if a is not deferred[0]):
        raise ValueError('fleet control cases did not pass')
    case = deferred[0]
    if candidate:
        if case['status'] != 'passed':
            raise ValueError('candidate marks the deferred local unreachable')
    elif case['status'] != 'failed' or 'expected true to be false' not in ' '.join(case['failureMessages']).lower():
        raise ValueError('bare official did not fail the deferred-local marker assertion')
    print(('Candidate PASS' if candidate else 'Bare official RED') + ': deferred-local unreachable marker; controls passed')


# Test files share a vitest worker, whose heap grows with every file it ran. In one run the Desktop suite of
# v1.1.2 reaches Node's 4 GB limit on this runner, patched or not. Official's CI runs it in two halves too.
JS_SHARDS = {'apps/desktop': 2}


def js_suite(root):
    """The failures of one root's whole suite, every shard of it."""
    count, red, seen = JS_SHARDS.get(root, 1), {}, set()
    for index in range(1, count + 1):
        ran = set()
        red.update(js(root, [], shard=f'{index}/{count}' if count > 1 else None, ran=ran))
        if not ran or ran & seen:
            raise ValueError('vitest shards are empty or overlap')
        seen |= ran
    # A worker lost before its file reported itself leaves that file out of the report altogether.
    with tempfile.TemporaryDirectory() as d:
        out = Path(d)/'files.json'
        sp.run(['pnpm', 'exec', 'vitest', 'list', '--filesOnly', '--json='+str(out)], cwd=root, check=True)
        wanted = {Path(r['file']).relative_to(Path(root).resolve()).as_posix() for r in json.loads(out.read_text())}
    if not wanted or seen != wanted:
        raise ValueError('vitest files never ran or are unknown: ' + ', '.join(sorted(seen ^ wanted)[:12]))
    return red


def js(root, files, *, fleet_candidate=None, shard=None, ran=None):
    if root == 'ui-tui':
        sp.run(['pnpm', 'run', 'build:ink'], cwd=root, check=True)
    with tempfile.TemporaryDirectory() as d:
        report = Path(d)/'vitest.json'
        part = ['--shard=' + shard] if shard else []
        p = sp.run(['pnpm', 'exec', 'vitest', 'run', *files, *part, '--no-cache', '--reporter=json', '--outputFile='+str(report)], cwd=root)
        reduced = sp.check_output([sys.executable, '-I', '-c', lab.JS_REPORT, report], text=True)
        failures = evidence.js_failures(p.returncode, reduced)
        rows = json.loads(report.read_text())['testResults']
        # A file whose worker died is reported as passed, without results or with pending ones. When another
        # test is red the exit code hides it.
        lost = [r['name'] for r in rows if any(a['status'] == 'pending' for a in r['assertionResults'])
                or r['status'] == 'passed' and not r['assertionResults']]
        if lost:
            raise ValueError('vitest never finished: ' + ', '.join(Path(n).name for n in lost[:12]))
        if fleet_candidate is not None:
            fleet_marker_evidence(rows, fleet_candidate)
        done = {Path(r['name']).relative_to(Path(root).resolve()).as_posix() for r in rows}
        if not set(files) <= done:
            raise ValueError('missing patch vitest file')
        if ran is not None:
            ran |= done
        # A red root is waived only for the same failing assertions, never another red file.
        return {Path(r['name']).relative_to(Path.cwd()).as_posix(): tuple(sorted(a['fullName'] for a in r['assertionResults'] if a['status']=='failed')) or ('collection: '+str(r.get('message')),)
                for r in rows if r['name'] in failures}


def browser_specs(files, *, candidate):
    """Desktop e2e specs belong to Playwright, not Vitest. Demand a result for each file."""
    root = Path('apps/desktop')
    sp.run(['just','electron-runtime'], check=True)
    sp.run(['just','desktop-build'], check=True)
    with tempfile.TemporaryDirectory() as d:
        report = Path(d)/'result.json'
        p = sp.run(['xvfb-run','-a','--server-args=-screen 0 1280x1024x24','pnpm','exec','playwright','test',
                    '--workers=1','--retries=0','--reporter=json',*[p.removeprefix('apps/desktop/') for p in files]],
                   cwd=root, env={**os.environ, 'PLAYWRIGHT_JSON_OUTPUT_NAME':str(report)})
        data = json.loads(report.read_text()); ran = set(); failed = set()
        def visit(suite):
            for spec in suite.get('specs', []):
                path = 'apps/desktop/e2e/' + spec['file']
                results = [r['status'] for t in spec['tests'] for r in t['results']]
                if any(s != 'skipped' for s in results): ran.add(path)
                if not spec['ok']: failed.add(path)
                if candidate and (not results or any(s != 'passed' for s in results)):
                    failed.add(path)
            for child in suite.get('suites', []): visit(child)
        visit(data)
        if data['errors'] or ran != set(files) or p.returncode != int(bool(failed)):
            raise ValueError('incomplete Playwright evidence: '+', '.join(set(files)-ran))
        return failed


def patch_checks(git, base, tip):
    changed = queue.changed_files(git, base, tip)
    tests = [p for p in queue.test_files(changed) if Path(p).is_file()]
    support = [p for p in changed if p.startswith(('tests/', 'tests-js/')) and p not in tests and Path(p).is_file()]
    overlay = lab.overlay(git, base, tip, tests+support)
    def run(*, candidate):
        py = [p for p in tests if p.endswith('.py')]
        red = set(python_files(py)[0]) if py else set()
        specs = [p for p in tests if p.startswith('apps/desktop/e2e/') and p.endswith('.spec.ts')]
        if specs: red.update(browser_specs(specs, candidate=candidate))
        for root in queue.JS_ROOTS:
            files = [p[len(root)+1:] for p in tests if p.startswith(root+'/') and p not in specs]
            if files:
                witness = candidate if tip in FLEET_TIPS.values() and root == 'apps/desktop' else None
                red.update(js(root, files, fleet_candidate=witness))
        return red
    candidate_failures = run(candidate=True)
    if candidate_failures:
        failed_files(candidate_failures)
    for root in queue.JS_ROOTS[:3]:
        if any(p.startswith(root+'/') and p.endswith(('.ts','.tsx','.mts')) for p in changed):
            sp.run(['pnpm','run','typecheck'], cwd=root, check=True)
    switch(git, overlay); failed = run(candidate=False)
    if candidate_failures:
        raise ValueError('patch tests fail on candidate: ' + ', '.join(sorted(candidate_failures)) +
                         '; failing bare-official overlay files: ' + ', '.join(sorted(failed)))
    for patch in queue.patches(git, base, tip):
        owned = queue.test_files(queue.changed_files(git, patch.sha+'^', patch.sha))
        if patch.test == 'red' and not set(owned).intersection(failed):
            failed_files(owned)
            raise ValueError(f'{patch.slug}: no failing test on bare official')


def passes_alone(run, path, trials=2):
    """Whether `path`, red inside a full run, is green every time it runs alone (`run` returns its failures)."""
    for _ in range(trials):
        if run(path):
            return False
    print('Flaky under load:', path)
    return True


# Tests that only hold in a process where related tests already ran, which is how official's own CI runs
# them (HERMES_TEST_POOLED=1): file -> the official neighbours that share its process here. The memory test
# counts whatever its first recovery imports as retained payload, so alone it is red on bare official too.
OFFICIAL_POOL = {
    'tests/gateway/test_shutdown_spool_limits.py': ('tests/gateway/test_pending_queue_spool.py',),
}


def passes_as_official_ci(path, cause, bare):
    """Whether a file red on its own, with the same failing tests on bare official, passes on the candidate
    when it runs the way official's CI runs it. Nothing is waived: the test has to pass."""
    def ids(lines):
        return {line.split(' - ')[0] for line in lines if line.startswith(('FAILED ', 'ERROR '))}
    peers = OFFICIAL_POOL.get(path)
    if not peers or not bare or cause[0] != bare[0] or not ids(cause[1]) or ids(cause[1]) != ids(bare[1]):
        return False
    return not python_files([*peers, path], pooled=True)[0]


def failed_files(paths):
    Path('failed-files.json').write_text(json.dumps(sorted(paths)[:12]))


def lane(kind):
    base, tip = os.environ['BASE'], os.environ['TIP']; git = Git(Path.cwd())
    if git('rev-parse', 'HEAD') != tip:
        raise ValueError('wrong candidate')
    if kind.isdecimal():
        i = int(kind); failed, completed = python_files([], i)
        (Path(os.environ['RUNNER_TEMP'])/f'shard-{i}.json').write_text(json.dumps(dict(slice=i,tip=tip,files=completed)))
        journey = 'tests/gateway/test_journey_compress_restart_fifo.py'
        if journey in failed:
            failed_files([journey])
            raise ValueError('required FIFO journey failed on candidate')
        if failed:
            switch(git, base)
            existing = [p for p in failed if Path(p).is_file()]
            bare = python_files(existing)[0] if existing else {}
            switch(git, tip)
            for path, cause in failed.items():
                if cause[1] and bare.get(path) == cause:
                    print('Bare control:', path, cause[0]); continue
                if passes_as_official_ci(path, cause, bare.get(path)):
                    print('Passes as official CI runs it:', path); continue
                trials = [python_files([path])[0] for _ in range(2)]
                if any(trials):
                    failed_files([path])
                    # Preserve test IDs, not raw stdout, temporary paths or mutable test data.
                    ids = [line.split(' - ')[0] for line in cause[1] if line.startswith(('FAILED tests/', 'ERROR tests/'))]
                    raise ValueError('unexplained Python failure: '+path+' '+', '.join(ids)[:800])
                print('Flaky under load:', path)
    elif kind in queue.JS_ROOTS[:3]:
        failed = js_suite(kind)
        if failed:
            switch(git, base); bare = js_suite(kind)
            switch(git, tip)
            # The rule of the Python shards: a file that fails only inside the full run, and not on
            # bare official, must pass alone twice on the candidate or it is the candidate's failure.
            bad = [p for p in sorted(failed) if bare.get(p) != failed[p]
                   and not passes_alone(lambda path: js(kind, [path[len(kind) + 1:]]), p)]
            if bad:
                failed_files(bad)
                raise ValueError('candidate-only vitest failures: '+', '.join(bad))
    elif kind == 'patch':
        patch_checks(git, base, tip)
    else:
        raise ValueError('invalid lane')


if __name__ == '__main__':
    cmd, arg = sys.argv[1:]
    if cmd == 'prepare':
        prepare(arg)
    elif cmd == 'lane':
        lane(arg)
    elif cmd == 'jobs':
        repo = os.environ['GITHUB_REPOSITORY']; attempt = int(os.environ['GITHUB_RUN_ATTEMPT'])
        require_jobs(api(f'repos/{repo}/actions/runs/{int(arg)}/attempts/{attempt}/jobs?per_page=100')['jobs'])
    elif cmd == 'union':
        verify_union(arg, json.loads(Path('manifest.json').read_text()),
                     [json.loads(p.read_text()) for p in Path('reports').rglob('*.json')]); print('Exact file union verified')
    else:
        raise SystemExit('unknown command')
