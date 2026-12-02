"""Dispatch once per released upstream object, published queue and controller revision."""
import os
import subprocess as sp

from .core import BUILD_TAG, STABLE_TAG, load_config
from .hosted import api, stable, tag_pin


def main():
    cfg = load_config(); repo = os.environ['GITHUB_REPOSITORY']
    base, build = stable(cfg.upstream, 'latest', STABLE_TAG), stable(cfg.dist, 'latest', BUILD_TAG)
    obj, seed = tag_pin(cfg.upstream, base), tag_pin(cfg.dist, build)
    pin = '/'.join([base, obj, build, seed])
    # Consult only this workflow's previous bot dispatches, not issue or PR text.
    page = 1; seen = False
    while True:
        runs = api(f'repos/{repo}/actions/workflows/shadow.yml/runs?branch=tools&actor=github-actions%5Bbot%5D&event=workflow_dispatch&per_page=100&page={page}')['workflow_runs']
        for run in runs:
            title = run['display_title']
            if title.startswith('Shadow latest ' + base + '/') and not title.startswith('Shadow latest ' + base + '/' + obj + '/'):
                raise ValueError('previously polled upstream tag moved')
            seen |= title == 'Shadow latest ' + pin and run['head_sha'] == os.environ['GITHUB_SHA']
        if len(runs) < 100: break
        page += 1
    if not seen:
        sp.run(['gh','workflow','run','shadow.yml','--repo',repo,'--ref','tools','-f','mode=latest','-f','pin='+pin],check=True)
    else:
        print('Already dispatched for these release objects and controller.')


if __name__ == '__main__':
    main()
