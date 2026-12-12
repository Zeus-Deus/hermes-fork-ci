"""The automatic publisher: turn one green gate run into the next distribution release, or do nothing.

It runs only in the `publish` environment of the CI controller, when a green gate hands it its own
run ID (gate job `handoff`): a gate the scheduled poll dispatched raises no workflow_run event, so
the gate itself must start the publication. Nothing but that number is taken from the caller; the
gate's evidence is verified here, after the gate run has finished. It publishes with
`publish.release` itself, the code behind `hq release`, and adds only what a machine without a
maintainer needs: the gate run as receipt, short-lived tokens of a GitHub App that is installed on
the distribution repository alone, and a fresh work clone.

Every reason not to publish that is nobody's fault (no App yet, a newer controller revision, a
newer official release, the build already out) ends the job green with a notice and one phone
notification: a green gate never ends in silence. Only a repeated trigger for a gate an earlier run
already handled stays quiet. Anything else stops it red and asks for one phone notification.

An `add` gate (patches the owner added to the published build, hqlib/add_gate.py) hands itself to
nobody: it is published only when the owner dispatches this workflow with its run ID, through the
same checks and the same App, and refused for any other dispatcher.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import hosted_verdict, publish
from . import queue as q
from .core import BUILD_TAG, EXIT_GATE, QUEUE, ROOT, STABLE_TAG, Stop, clone_git, load_config, queue_git, read_json, \
    version_key, write_json
from .hosted import api, stable, tag_pin
from .shadow_poll import build_base

CI = hosted_verdict.REPO
DIST, DIST_ID, UPSTREAM = 'Zeus-Deus/hermes-fork', 1477949127, 'NousResearch/hermes-agent'
PERMISSIONS = {'contents': 'write', 'workflows': 'write', 'metadata': 'read'}


GATE_WAIT, GATE_PAUSE = 30 * 60, 20
named: dict = {}   # the releases the gate names, once read: a failure before that has no names to report


class Skip(Exception):
    """Nothing to publish, and nothing is wrong. `quiet`: the owner has already been told."""

    def __init__(self, reason: str, quiet: bool = False):
        super().__init__(reason)
        self.quiet = quiet


def mask(value: str) -> None:
    print(f'::add-mask::{value}', flush=True)


def plain(text) -> str:
    return ' '.join(re.sub(r'[^A-Za-z0-9 ()_.,/+-]', ' ', str(text)).split())[:160]


def emit(**values) -> None:
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for name, value in values.items():
            if not re.fullmatch(r'[A-Za-z0-9 ()_.,:/+-]{1,200}', str(value)):
                raise ValueError('invalid output')
            print(f'{name}={value}', file=out)


class Publisher:
    """Tokens of the publisher App: minted here, narrowed to the distribution, replaced before they age."""

    def __init__(self, app_id: str, key: str):
        if not re.fullmatch(r'[A-Za-z0-9.]{1,40}', app_id) or 'PRIVATE KEY' not in key:
            raise Stop('publisher App: the stored App ID or private key is malformed', EXIT_GATE)
        self.app_id, self.key = app_id, key
        self.installation = self.token = None
        self.minted = 0.0

    def _jwt(self) -> str:
        def part(value) -> bytes:
            return base64.urlsafe_b64encode(json.dumps(value, separators=(',', ':')).encode()).rstrip(b'=')
        now = int(time.time())
        signing = part({'alg': 'RS256', 'typ': 'JWT'}) + b'.' + part({'iat': now - 60, 'exp': now + 540, 'iss': self.app_id})
        # The key reaches openssl through a pipe: not on disk, not in an argument, not in its environment.
        read, write = os.pipe()
        try:
            os.write(write, self.key.encode())
            os.close(write)
            signature = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', f'/dev/fd/{read}'], input=signing,
                                       capture_output=True, pass_fds=(read,), check=True).stdout
        except (OSError, subprocess.SubprocessError):
            raise Stop('publisher App: the private key could not sign', EXIT_GATE) from None
        finally:
            os.close(read)
        return (signing + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()

    def _call(self, method: str, path: str, bearer: str, body=None):
        request = urllib.request.Request(
            'https://api.github.com' + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={'Authorization': 'Bearer ' + bearer, 'Accept': 'application/vnd.github+json',
                     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'hermes-fork-ci'})
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                data = reply.read()
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            raise Stop(f'publisher App: GitHub answered HTTP {code} to {method} {path.split("?")[0]}', EXIT_GATE) from None
        except Exception:   # noqa: BLE001 - never echo a transport error of a request that carries a credential
            raise Stop(f'publisher App: no answer to {method} {path.split("?")[0]}', EXIT_GATE) from None
        return json.loads(data) if data else None

    def check(self) -> None:
        """Refuse an App that may do more, or reach more, than publishing needs."""
        jwt = self._jwt()
        if self._call('GET', '/app', jwt)['permissions'] != PERMISSIONS:
            raise Stop('publisher App: its permissions must be exactly contents write, workflows write, '
                       'metadata read', EXIT_GATE)
        installs = self._call('GET', '/app/installations?per_page=100', jwt)
        if (len(installs) != 1 or installs[0]['account']['login'] != DIST.split('/')[0]
                or installs[0]['repository_selection'] != 'selected' or installs[0].get('suspended_at')):
            raise Stop('publisher App: it must be installed exactly once, on selected repositories of the owner', EXIT_GATE)
        self.installation = int(installs[0]['id'])
        # Which repositories? Only an installation token can list them; this one can read names, no more.
        probe = self._call('POST', f'/app/installations/{self.installation}/access_tokens', jwt,
                           {'permissions': {'metadata': 'read'}})['token']
        mask(probe)
        reach = self._call('GET', '/installation/repositories?per_page=100', probe)
        self._call('DELETE', '/installation/token', probe)
        if reach['total_count'] != 1 or [r['id'] for r in reach['repositories']] != [DIST_ID]:
            raise Stop('publisher App: it must be installed on the distribution repository only', EXIT_GATE)

    def fresh(self) -> str:
        """A token that is good for the next step: an hour's token would not outlive a rehearsal."""
        if self.token is None or time.monotonic() - self.minted > 30 * 60:
            data = self._call('POST', f'/app/installations/{self.installation}/access_tokens', self._jwt(),
                              {'repository_ids': [DIST_ID], 'permissions': PERMISSIONS})
            if (data.get('permissions') != PERMISSIONS or data.get('repository_selection') != 'selected'
                    or [r['id'] for r in data.get('repositories', [])] != [DIST_ID]):
                raise Stop('publisher App: GitHub issued a token of another scope', EXIT_GATE)
            self.token, self.minted = data['token'], time.monotonic()
            mask(self.token)
            self._git()
        return self.token

    def _git(self) -> None:
        """Let git reach the distribution over HTTPS as the App. Process environment only."""
        basic = base64.b64encode(f'x-access-token:{self.token}'.encode()).decode()
        mask(basic)
        https = f'https://github.com/{DIST}.git'
        pairs = [(f'url.{https}.insteadOf', f'git@github.com:{DIST}.git'),
                 (f'http.{https}.extraheader', f'AUTHORIZATION: basic {basic}')]
        os.environ.update({'GIT_CONFIG_COUNT': str(len(pairs)), 'GIT_TERMINAL_PROMPT': '0'})
        for i, (key, value) in enumerate(pairs):
            os.environ.update({f'GIT_CONFIG_KEY_{i}': key, f'GIT_CONFIG_VALUE_{i}': value})


def page_status(repo: str, suffix: str = '') -> int:
    request = urllib.request.Request(f'https://github.com/{repo}{suffix}', headers={'User-Agent': 'hermes-fork-ci'})
    for pause in (5, 20, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return reply.status
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code not in (429, 500, 502, 503, 504) or pause is None:
                return code
        except Exception:   # noqa: BLE001
            if pause is None:
                return 0
        time.sleep(pause)
    return 0


def actions_off(cfg) -> bool:
    """Witness that Actions are disabled on the distribution, without the administration right the
    setting needs: a public repository with Actions disabled serves no Actions page (404) and has
    never had a workflow run. The controller's own page is the control that the probe still
    tells the two apart. Any other answer counts as "not off"."""
    info, runs = api(f'repos/{cfg.dist}'), api(f'repos/{cfg.dist}/actions/runs?per_page=1')
    return (info['id'] == DIST_ID and info['private'] is False and runs['total_count'] == 0
            and page_status(cfg.dist) == 200 and page_status(cfg.dist, '/actions') == 404
            and page_status(CI, '/actions') == 200)


def settled(run_id: int) -> dict:
    """The gate run once it has finished. Its handoff job starts this run while the gate is still
    closing, and only a finished run has a conclusion and final jobs to verify."""
    deadline = time.monotonic() + GATE_WAIT
    while True:
        run = api(f'repos/{CI}/actions/runs/{run_id}')
        if run.get('status') == 'completed':
            return run
        if time.monotonic() > deadline:
            raise Stop(f'gate run {run_id} did not finish within {GATE_WAIT // 60} minutes', EXIT_GATE)
        time.sleep(GATE_PAUSE)


def handled(run_id: int) -> int | None:
    """An earlier publish run for this gate that ended green, whatever it decided. Its decision
    stands and the owner was told then, so a repeated trigger is a no-op. A run that failed or was
    cancelled does not count: triggering it again continues the publication."""
    mine, page = int(os.environ.get('GITHUB_RUN_ID') or 0), 1
    title = re.compile(rf'Publish after gate {run_id}(?: \(repeat\))?')
    while True:
        runs = api(f'repos/{CI}/actions/workflows/publish.yml/runs?branch=tools&status=success'
                   f'&per_page=100&page={page}')['workflow_runs']
        for run in runs:
            if run['id'] != mine and run.get('conclusion') == 'success' and title.fullmatch(run.get('display_title') or ''):
                return run['id']
        if len(runs) < 100:
            return None
        page += 1


def owner_dispatched() -> bool:
    """Whether the owner alone started this publish run, and every attempt of it."""
    me = api(f"repos/{CI}/actions/runs/{int(os.environ['GITHUB_RUN_ID'])}")
    return me['actor']['id'] == me['triggering_actor']['id'] == hosted_verdict.OWNER


def decide(cfg, run_id: int, sha: str, configured: bool):
    """Is this gate run still the release to make? Returns its verified evidence and candidate bundle."""
    run = settled(run_id)
    title = hosted_verdict.TITLE.fullmatch(run.get('display_title') or '')
    added = hosted_verdict.ADD_TITLE.fullmatch(run.get('display_title') or '')
    if run.get('path') != '.github/workflows/shadow.yml' or run.get('conclusion') != 'success':
        # Not green: a red gate reports itself (gate jobs incident, alert); there was nothing to hand over.
        raise Skip('this is not a green gate', quiet=True)
    if not title and not added:
        raise Skip('this green gate tested a fixture, not a new official release')
    base_tag, _, build, _ = (title or added).groups()
    emit(base_tag=base_tag, build=build)
    named.update(base_tag=base_tag, build=build)
    if added and not owner_dispatched():
        raise Stop(f'gate {run_id} added patches to {build}: only the owner publishes it, by dispatching this workflow', EXIT_GATE)
    if earlier := handled(run_id):
        raise Skip(f'publish run {earlier} already handled gate {run_id}', quiet=True)
    if not configured:
        raise Skip('the publisher App is not configured (environment publish has no App ID and key); '
                   f'the gate for {base_tag} is green and nothing was published')
    if run.get('head_sha') != sha or api(f'repos/{CI}/git/ref/heads/tools')['object']['sha'] != sha:
        raise Skip('the controller changed since this gate ran; the poll tests again on the new revision')
    official = stable(cfg.upstream, 'latest', STABLE_TAG)
    if official != base_tag:
        raise Skip(f'the latest official release is now {official}; this gate tested {base_tag}')
    verdict, bundle = hosted_verdict.candidate(run_id, sha)
    if tag_pin(cfg.upstream, base_tag) != verdict['base_object']:
        raise Stop(f'the official tag {base_tag} is not the object the gate tested', EXIT_GATE)
    latest = stable(cfg.dist, 'latest', BUILD_TAG)
    if added:
        # Still the build it added to, on this official release, and the candidate is more than it.
        # Its ancestry is checked with the commits themselves before anything is tagged (publish.release).
        if latest == build:
            current = build_base(cfg.dist, build, tag_pin(cfg.dist, build))
            if current != base_tag or api(f'repos/{cfg.dist}/commits/{build}')['sha'] == verdict['tip']:
                raise Stop(f'the add gate does not describe {build} on {base_tag} plus patches', EXIT_GATE)
        elif api(f'repos/{cfg.dist}/commits/{latest}')['sha'] != verdict['tip']:
            raise Skip(f'{latest} was published since this gate added patches to {build}')
        return verdict, bundle
    if latest == build:
        current = build_base(cfg.dist, build, tag_pin(cfg.dist, build))
        if version_key(base_tag) <= version_key(current):
            raise Skip(f'{build} is already built on {current}')
    elif api(f'repos/{cfg.dist}/commits/{latest}')['sha'] != verdict['tip']:
        raise Skip(f'{latest} was published since this gate replayed {build}')
    # Otherwise the latest release already is this candidate: an earlier run promoted it and did
    # not finish. publish.recover continues from there.
    return verdict, bundle


def materialize(cfg, verdict: dict, bundle: bytes):
    """The release machine's two checkouts, built from official history and the verified bundle only."""
    clone = clone_git(cfg, create=True)
    base_tag, tip = verdict['base_tag'], verdict['tip']
    clone('fetch', '--quiet', '--no-tags', 'origin', f'+refs/tags/{base_tag}:refs/tags/{base_tag}')
    path = Path(os.environ['RUNNER_TEMP']) / 'candidate.bundle'
    path.write_bytes(bundle)
    clone('bundle', 'verify', path)
    clone('fetch', '--quiet', '--no-tags', path, f'+refs/heads/candidate:refs/heads/{QUEUE}')
    if (clone('rev-parse', f'refs/heads/{QUEUE}') != tip or clone('rev-parse', f'refs/tags/{base_tag}') != verdict['base_object']
            or clone('rev-parse', f'{base_tag}^{{commit}}') != verdict['base_sha']
            or clone('merge-base', tip, verdict['base_sha']) != verdict['base_sha']):
        raise Stop('the candidate bundle does not hold the tested commit on the tested official release', EXIT_GATE)
    git = queue_git(cfg)
    base, patches = q.load(git, tip)
    if git('rev-parse', 'HEAD') != tip or base != base_tag or not patches:
        raise Stop('the queue checkout is not the tested candidate', EXIT_GATE)
    return git, len(patches)


def why(cfg, stop: Stop) -> str:
    state = read_json(publish.state_file(cfg)) or {}
    if 'withdrawn' in state:
        return f"update drill failed after publishing {state['tag']}, " + (
            f"{state['previous']} is latest again" if state['withdrawn'] else f"restore {state['previous']} by hand")
    if state:
        return f"publishing {state['tag']} stopped after stage {state['stage']}"
    return 'publisher ' + str(stop).splitlines()[0]


def check_only(cfg, app_id: str, key: str) -> None:
    """The owner's dry run after setting the App up: prove the credentials and their reach. No write."""
    if not (app_id and key):
        print('::notice title=Publisher App::not configured: environment publish has no App ID and key')
        return
    publisher = Publisher(app_id, key)
    publisher.check()
    publish.dist_token = publisher.fresh
    if publish.gh('api', f'repos/{cfg.dist}', '--jq', '.id') != str(DIST_ID):
        raise Stop('publisher App: its token cannot read the distribution repository', EXIT_GATE)
    if not actions_off(cfg):
        raise Stop(f'GitHub Actions do not look disabled on {cfg.dist}', EXIT_GATE)
    print(f'::notice title=Publisher App::ready: installed on {cfg.dist} only, with exactly the three '
          'permissions; Actions are off there. Nothing was written.')


def main() -> None:
    cfg = load_config()
    if ((os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_REF'], cfg.dist, cfg.upstream)
            != (CI, 'refs/heads/tools', DIST, UPSTREAM)):
        raise SystemExit('Not the trusted controller.')
    # Taken out of the environment at once: no git, gh or openssl child process inherits the key.
    app_id, key = os.environ.pop('PUBLISHER_APP_ID', '').strip(), os.environ.pop('PUBLISHER_APP_PRIVATE_KEY', '')
    if not os.environ.get('SOURCE_RUN'):
        try:
            return check_only(cfg, app_id, key)
        except Stop as stop:
            print(f'\n✗ {stop}', file=sys.stderr, flush=True)
            sys.exit(stop.code)
    sha, run_id = os.environ['GITHUB_SHA'], int(os.environ['SOURCE_RUN'])
    link = f"{os.environ['GITHUB_SERVER_URL']}/{CI}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    try:
        try:
            verdict, bundle = decide(cfg, run_id, sha, bool(app_id and key))
        except Skip as skip:
            print(f'::notice title=Nothing published::{skip}')
            if skip.quiet:
                return emit(outcome='skipped')
            return emit(outcome='skipped', notify='not-published', reason=plain(skip), link=link)
        publisher = Publisher(app_id, key)
        publisher.check()
        publisher.fresh()   # before the first git command that talks to the distribution
        publish.dist_token, publish.actions_off = publisher.fresh, actions_off
        git, count = materialize(cfg, verdict, bundle)
        state = publish.release(cfg, git, ci_run=str(run_id), controller=sha)
    except Stop as stop:
        emit(outcome='failed', notify='publish-failed' if named else 'not-published', reason=plain(why(cfg, stop)), link=link)
        print(f'\n✗ {stop}', file=sys.stderr, flush=True)
        sys.exit(stop.code)
    except Exception:
        emit(outcome='failed', notify='publish-failed' if named else 'not-published',
             reason='the publisher stopped unexpectedly', link=link)
        raise
    write_json(ROOT / 'release-evidence.json', state)
    emit(outcome='published', notify='ready', tag=state['tag'], patches=count)
    print(f"::notice title=Published::{state['tag']}: {state['title']}")


if __name__ == '__main__':
    main()
