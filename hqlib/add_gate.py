"""The owner's add gate: patches added on top of the published build between official releases.

The gate takes them from reviewed data in this controller, never from a branch. The directory
`ci/add/<tag object of the published build>/` holds `index.json` and, per added commit in order,
`<name>.diff` (binary, full index) and `<name>.message` (the exact message). The index pins the
official base commit, the build's commit and the commit the replay must end on. The controller
re-creates each commit on top of the build with the recorded author and author date, its own
identity as committer and the committer date equal to the author date (as `hosted.replay_pick`
does), and refuses anything but the pinned tip. Keyed by one build's tag object, the data is inert
for every other build.

Maintainer side: write the data for the local queue and print the tip the gate will build. Only
scratch clones are written; no ref of the work clone is touched.

  python3 -m hqlib.add_gate <work clone> <published build tag> <local queue tip>
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from . import queue
from .core import BUILD_TAG, ROOT, Git, Stop, load_config

DATA = ROOT / 'ci' / 'add'
SHA = re.compile('[0-9a-f]{40}')
NAME = re.compile(r'[0-9]{2}-[a-z0-9][a-z0-9-]{0,60}')
DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})')
# Like a fresh hosted runner: no user or system git configuration changes a diff, an apply or a commit.
CLEAN = {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}


def load(folder: Path) -> dict:
    """The index of one data directory, refused unless every field has its exact shape."""
    try:
        index = json.loads((folder / 'index.json').read_text())
        rows = index['commits']
        ok = (set(index) == {'build', 'base', 'seed', 'tip', 'commits'} and BUILD_TAG.fullmatch(index['build'])
              and all(isinstance(index[k], str) and SHA.fullmatch(index[k]) for k in ('base', 'seed', 'tip'))
              and isinstance(rows, list) and rows and len({r['name'] for r in rows}) == len(rows)
              and all(set(r) == {'name', 'author', 'email', 'date'} and NAME.fullmatch(r['name'])
                      and all(isinstance(r[k], str) and r[k] and '\n' not in r[k] for k in ('author', 'email'))
                      and DATE.fullmatch(r['date']) for r in rows))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Stop(f'add data {folder.name}: unreadable index') from exc
    if not ok:
        raise Stop(f'add data {folder.name}: malformed index')
    return index


def build(git: Git, cfg, folder: Path, rows: list[dict]) -> str:
    """Re-create the recorded commits on the checked-out commit, exactly; returns the new HEAD."""
    for row in rows:
        name = row['name']
        # No fuzz, no three-way merge: the recorded context must match byte for byte.
        git('apply', '--index', '--whitespace=nowarn', str(folder / (name + '.diff')), env=CLEAN)
        tree = git('write-tree')
        if tree == git('rev-parse', 'HEAD^{tree}'):
            raise Stop(f'add data {folder.name}: {name} changes nothing')
        env = {**CLEAN, 'GIT_AUTHOR_NAME': row['author'], 'GIT_AUTHOR_EMAIL': row['email'], 'GIT_AUTHOR_DATE': row['date'],
               'GIT_COMMITTER_NAME': cfg.name, 'GIT_COMMITTER_EMAIL': cfg.email, 'GIT_COMMITTER_DATE': row['date']}
        commit = git('commit-tree', '--no-gpg-sign', tree, '-p', 'HEAD', '-F', str(folder / (name + '.message')), env=env)
        git('checkout', '-q', '--detach', commit)
    return git('rev-parse', 'HEAD')


def replay(git: Git, cfg, folder: Path, build_tag: str, base: str, seed: str) -> str:
    """The gate's step: the reviewed added commits on top of the checked-out published build, ending
    on the pinned tip or not at all."""
    if not (folder / 'index.json').is_file():
        raise Stop(f'no reviewed add data for {build_tag} ({folder.name}) in this controller')
    index = load(folder)
    if (index['build'], index['base'], index['seed']) != (build_tag, base, seed) or git('rev-parse', 'HEAD') != seed:
        raise Stop(f'add data {folder.name} pins another build or official base')
    tip = build(git, cfg, folder, index['commits'])
    if tip != index['tip']:
        raise Stop(f'add replay ended on {tip}; the reviewed data pins {index["tip"]}')
    if tip == seed or not git.ok('merge-base', '--is-ancestor', seed, tip):
        raise Stop('add replay does not extend the published build')
    return tip


def _scratch(source: Path, path: Path) -> Git:
    subprocess.run(['git', 'clone', '-q', '--shared', '--no-checkout', str(source), str(path)], check=True,
                   env={**os.environ, **CLEAN})
    return Git(path, env=CLEAN)


def _raw(git: Git, *args) -> bytes:
    return subprocess.run(['git', '-C', str(git.cwd), *args], check=True, capture_output=True,
                          env={**os.environ, **CLEAN}).stdout


def pin(cfg, clone: Path, build_tag: str, queue_tip: str, *, dist_url: str | None = None, data: Path = DATA) -> str:
    """Write ci/add/<build tag object>/ for `queue_tip` = `build_tag` + N commits; return the gate's tip."""
    if not BUILD_TAG.fullmatch(build_tag):
        raise Stop(f'{build_tag} is not a build tag')
    tip = Git(clone)('rev-parse', '--verify', queue_tip + '^{commit}')   # read only
    with tempfile.TemporaryDirectory() as tmp:
        work = _scratch(clone, Path(tmp) / 'write')
        work('config', 'user.name', cfg.name); work('config', 'user.email', cfg.email)
        # The distribution is the authority for the build tag, whatever the work clone holds.
        work('fetch', '-q', '--no-tags', dist_url or f'https://github.com/{cfg.dist}.git',
             f'+refs/tags/{build_tag}:refs/tags/{build_tag}')
        seed_object = work('rev-parse', f'refs/tags/{build_tag}')
        seed = work('rev-parse', f'{build_tag}^{{commit}}')
        if work('cat-file', '-t', seed_object) != 'tag':
            raise Stop(f'{build_tag} is not an annotated build tag')
        base_tag, published = queue.load(work, seed)
        base = work('rev-parse', f'{base_tag}^{{commit}}')
        declared = [line.split()[1:] for line in work('tag', '-l', '--format=%(contents)', build_tag).splitlines()
                    if line.startswith('Base: ')]
        if declared != [[base_tag, base]] or not published:
            raise Stop(f'{build_tag} does not declare the official base {base_tag} its history has')
        if tip == seed or not work.ok('merge-base', '--is-ancestor', seed, tip) or work('rev-list', '--merges', f'{seed}..{tip}'):
            raise Stop(f'{queue_tip} is not {build_tag} plus one or more commits of its own')
        shas = work('rev-list', '--reverse', '--first-parent', f'{seed}..{tip}').split()
        folder = data / seed_object
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        try:
            rows = []
            for i, sha in enumerate(shas, 1):
                patch = queue.patches(work, sha + '~1', sha)[0]
                name = f'{i:02d}-' + (patch.slug if queue.SLUG.fullmatch(patch.slug) else sha[:12])
                headers, _, message = _raw(work, 'cat-file', 'commit', sha).partition(b'\n\n')
                if any(line.startswith(b'encoding ') for line in headers.splitlines()):
                    raise Stop(f'{name}: a message in another encoding than UTF-8 is not supported')
                (folder / (name + '.message')).write_bytes(message)
                (folder / (name + '.diff')).write_bytes(
                    _raw(work, 'diff-tree', '-p', '--binary', '--full-index', '--no-renames', sha + '~1', sha))
                author = work('show', '-s', '--format=%an%x00%ae%x00%aI', sha).split('\x00')
                rows.append(dict(zip(('name', 'author', 'email', 'date'), [name, *author])))
            work('checkout', '-q', '--detach', seed)
            candidate = build(work, cfg, folder, rows)
            (folder / 'index.json').write_text(json.dumps(dict(build=build_tag, base=base, seed=seed, tip=candidate,
                                                               commits=rows), indent=2) + '\n')
            # What the gate will do, with this controller's own code, from the written data alone.
            check = _scratch(clone, Path(tmp) / 'verify')
            check('fetch', '-q', '--no-tags', str(work.cwd), f'+refs/tags/{build_tag}:refs/tags/{build_tag}')
            check('checkout', '-q', '--detach', seed)
            if replay(check, cfg, folder, build_tag, base, seed) != candidate:
                raise Stop('the second replay differs from the first')
            if check('rev-parse', 'HEAD^{tree}') != work('rev-parse', tip + '^{tree}'):
                raise Stop(f'the replayed tree differs from {queue_tip}')
            identity = lambda patches: [(p.slug, p.sources, p.test, p.subject, p.body, p.author) for p in patches]  # noqa: E731
            if identity(queue.patches(check, seed, candidate)) != identity(queue.patches(work, seed, tip)):
                raise Stop('the replayed patches differ from the local ones')
            if load(folder)['tip'] != candidate:
                raise Stop('index.json does not pin the replayed tip')
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)   # no half-written data to commit by mistake
            raise
    print(f'{build_tag} ({seed_object}) + {len(rows)}: ci/add/{seed_object}/')
    print(f'candidate {candidate}')
    return candidate


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    try:
        pin(load_config(), Path(sys.argv[1]).expanduser(), sys.argv[2], sys.argv[3])
    except Stop as stop:
        raise SystemExit(f'✗ {stop}')
