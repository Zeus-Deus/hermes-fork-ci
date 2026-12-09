"""Dispatch once per released upstream object, published queue and controller revision."""
import os
import subprocess as sp

from .core import BUILD_TAG, STABLE_TAG, load_config, version_key
from .hosted import SHA, api, outputs, stable, tag_pin


def build_base(dist, build, seed):
    """The official release a published build declares in its annotated tag (`Base: <tag> <commit>`)."""
    tag = api(f'repos/{dist}/git/tags/{seed}')
    rows = [line.split() for line in tag['message'].splitlines() if line.startswith('Base: ')]
    if tag['tag'] != build or tag['object']['type'] != 'commit' or len(rows) != 1 or len(rows[0]) != 3:
        raise ValueError('build tag does not name one official base')
    _, base, commit = rows[0]
    if not STABLE_TAG.fullmatch(base) or BUILD_TAG.fullmatch(base) or not SHA.fullmatch(commit):
        raise ValueError('build tag names an invalid official base')
    return base


def approved_since(last, base, build):
    """Number of a repair the owner merged after the last gate for this release pair, for its incident."""
    from . import repairs
    for fix in repairs.approved():
        if fix.merged_at > last and fix.issue and repairs.incident_issue(fix.issue, base, build):
            return fix.number
    return None


def main():
    cfg = load_config(); repo = os.environ['GITHUB_REPOSITORY']
    base, build = stable(cfg.upstream, 'latest', STABLE_TAG), stable(cfg.dist, 'latest', BUILD_TAG)
    obj, seed = tag_pin(cfg.upstream, base), tag_pin(cfg.dist, build)
    pin = '/'.join([base, obj, build, seed])
    # A build that already carries the newest official release is not a candidate: testing it
    # against itself can only fail the update drill, and there is nothing to publish.
    current = build_base(cfg.dist, build, seed)
    if version_key(base) <= version_key(current):
        print(f'{build} is built on {current}; the latest official release is {base}. Nothing to test.')
        return
    # Phase 1b order: the first new-official rehearsal follows, never races,
    # two complete manual fixture verdicts from this exact controller.
    if base == 'v0.23.6' and build == 'v0.0.2':
        fixtures = api(f'repos/{repo}/actions/workflows/shadow.yml/runs?branch=tools&head_sha={os.environ["GITHUB_SHA"]}&event=workflow_dispatch&status=success&per_page=100')['workflow_runs']
        if not {'Shadow fixture cold', 'Shadow fixture warm'} <= {r['display_title'] for r in fixtures if r['head_sha'] == os.environ['GITHUB_SHA'] and r['conclusion'] == 'success'}:
            print('Waiting for successful cold and warm fixture verdicts on this revision.')
            return
    # Consult this workflow's previous bot dispatches; for approved repairs, ids and Luigi's fixed marker only.
    page = 1; seen = False; known = False; last = ''
    while True:
        runs = api(f'repos/{repo}/actions/workflows/shadow.yml/runs?branch=tools&actor=github-actions%5Bbot%5D&event=workflow_dispatch&per_page=100&page={page}')['workflow_runs']
        for run in runs:
            title = run['display_title']
            if title.startswith('Shadow latest ' + base + '/') and not title.startswith('Shadow latest ' + base + '/' + obj + '/'):
                raise ValueError('previously polled upstream tag moved')
            known |= title.startswith('Shadow latest ' + base + '/')
            seen |= title == 'Shadow latest ' + pin and run['head_sha'] == os.environ['GITHUB_SHA']
            if title == 'Shadow latest ' + pin:
                last = max(last, run.get('created_at') or '')
        if len(runs) < 100: break
        page += 1
    if seen and (fresh := approved_since(last, base, build)):
        print(f'The owner approved Luigi repair #{fresh} after the last gate for these releases: testing again.')
        seen = False
    if not seen:
        sp.run(['gh','workflow','run','shadow.yml','--repo',repo,'--ref','tools','-f','mode=latest','-f','pin='+pin],check=True)
        if not known:   # the first gate ever dispatched for this official release: tell the owner once
            outputs(seen=base, build=build)
    else:
        print('Already dispatched for these release objects and controller.')


if __name__ == '__main__':
    main()
