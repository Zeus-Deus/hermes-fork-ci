"""Sign a repair request for Luigi on the gate's incident issue, and publish its repair base.

Luigi (the repair agent, Zeus-Deus/luigi-fixer) admits a CI incident only with a receipt signed by
this controller (Ed25519; Luigi pins the public key) that names a failed run GitHub itself reports.
Format, exactly as luigi_check/receipt.py verifies it, once in the issue body:

    ```luigi-receipt
    <base64url(payload JSON)>.<base64url(signature over b"luigi-receipt-v1\\n" + payload)>
    ```

Runs as job `receipt` of the gate, environment `reporter` (tools only), after `incident` wrote the
issue. Only this controller's code runs here, never candidate code; git only stores and moves objects.
Its two secrets leave the environment at once and live in 0600 files under RUNNER_TEMP:

- LUIGI_RECEIPT_KEY signs one payload per red gate.
- REPAIRS_DEPLOY_KEY (write deploy key of Zeus-Deus/hermes-fork-repairs, Actions disabled there)
  publishes the repair base as branch ci-base/<sha>, and a failing patch that exists only in the
  candidate as ci-patch/<sha>. Nothing is pushed to the distribution or to this repository.

A receipt is written only when the failure names exactly one patch: the replay stopped at it, or
every failed test file belongs to it. Otherwise the incident stays for the owner (he had the push).
"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import re
import subprocess as sp
import time
import zipfile

from . import queue
from .core import Git, load_config
from .hosted import SHA, api
from .shadow_report import RED, gather, marker_of, mode_of, pages, trusted_run

CI, CI_ID = 'Zeus-Deus/hermes-fork-ci', 1481063189
REPAIRS = 'Zeus-Deus/hermes-fork-repairs'
ACTIONS_BOT = 41898282
LABEL = 'ci-repair'
DOMAIN = b'luigi-receipt-v1\n'
HEADER = '<!-- luigi-receipt -->'
INCIDENT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def safe_path(p) -> bool:
    """The rule Luigi applies to every path of a receipt (luigi_check/receipt.py)."""
    return (isinstance(p, str) and 0 < len(p) <= 300 and not p.startswith('/') and '\\' not in p
            and all(part not in ('', '.', '..') for part in p.split('/')) and p.isprintable())


def incident_id(mode: str, base_tag: str, slug: str) -> str:
    text = re.sub(r'[^A-Za-z0-9._-]', '-', f'{"" if mode == "latest" else mode + "-"}{base_tag}-{slug}')[:64]
    if not INCIDENT.match(text):
        raise ValueError('invalid incident id')
    return text


def payload(**fields) -> bytes:
    keys = {'v', 'issues_repo_id', 'issue', 'incident', 'run_id', 'run_attempt', 'controller_sha', 'base', 'patch',
            'failure', 'paths', 'issued_at'}
    if set(fields) != keys:
        raise ValueError('receipt fields')
    return json.dumps(fields, sort_keys=True, separators=(',', ':')).encode()


def block(data: bytes, signature: bytes) -> str:
    return f'```luigi-receipt\n{b64(data)}.{b64(signature)}\n```'


def secret_file(name: str, value: str) -> Path:
    path = Path(os.environ['RUNNER_TEMP']) / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(value if value.endswith('\n') else value + '\n')
    return path


def sign(data: bytes, key: Path) -> bytes:
    """Ed25519 over the domain-separated payload; verified with the derived public key before use."""
    tmp = Path(os.environ['RUNNER_TEMP'])
    msg, sig, pub = tmp / 'receipt.msg', tmp / 'receipt.sig', tmp / 'receipt.pub.pem'
    msg.write_bytes(DOMAIN + data)
    sp.run(['openssl', 'pkeyutl', '-sign', '-inkey', key, '-rawin', '-in', msg, '-out', sig], check=True, capture_output=True)
    sp.run(['openssl', 'pkey', '-in', key, '-pubout', '-out', pub], check=True, capture_output=True)
    sp.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-inkey', pub, '-rawin', '-in', msg, '-sigfile', sig],
           check=True, capture_output=True)
    print('Reporter public key (Luigi pins this):', ' '.join(pub.read_text().split()))
    return sig.read_bytes()


def artifact(endpoint, rid, name, member, cap):
    for row in pages(endpoint + f'/actions/runs/{rid}/artifacts', 'artifacts'):
        if row['name'] == name and 0 < row['size_in_bytes'] <= cap:
            blob = sp.check_output(['gh', 'api', endpoint + f'/actions/artifacts/{row["id"]}/zip'])
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                if member in archive.namelist() and archive.getinfo(member).file_size <= cap:
                    return archive.read(member)
    return None


def choose(git, failure, facts, hints, patches):
    """(base, patch) of the one patch the failure names, or None."""
    if failure == 'replay_conflict':
        return facts['last_pick'], facts['patch_sha']
    shas = [p.sha for p in patches]
    if facts.get('patch_sha') in shas:                    # the owner's negative control names its patch
        chosen = facts['patch_sha']
    else:
        files = {sha: set(queue.changed_files(git, sha + '^', sha)) for sha in shas}
        owners = {sha for sha, owned in files.items() if owned & set(hints)}
        if not hints or len(owners) != 1 or not set(hints) <= files[next(iter(owners))]:
            return None
        chosen = owners.pop()
    return git('rev-parse', chosen + '^'), chosen


def remote_refs(git, remote, names) -> dict:
    rows = (line.split('\t') for line in git('ls-remote', remote, *names).splitlines())
    return {ref: sha for sha, ref in rows}


def publish(git, refs, deploy_key):
    """Create ci-base/<sha> (and ci-patch/<sha>) in the repairs repo. Never forced; read back."""
    meta = api('meta')
    known = Path(os.environ['RUNNER_TEMP']) / 'known_hosts'
    known.write_text(''.join(f'github.com {k}\n' for k in meta['ssh_keys']))
    ssh = (f'ssh -i {deploy_key} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes '
           f'-o UserKnownHostsFile={known}')
    remote = f'https://github.com/{REPAIRS}.git'
    names = [f'refs/heads/{ref}' for ref in refs]
    have = remote_refs(git, remote, names)
    wanted = [f'{sha}:refs/heads/{ref}' for ref, sha in refs.items() if have.get(f'refs/heads/{ref}') != sha]
    if wanted:
        git('push', '-q', f'git@github.com:{REPAIRS}.git', *wanted, env={'GIT_SSH_COMMAND': ssh})
    have = remote_refs(git, remote, names)
    if any(have.get(f'refs/heads/{ref}') != sha for ref, sha in refs.items()):
        raise ValueError('repair base is not readable from the repairs repository')
    for ref in refs:
        print(f'Published for Luigi: {REPAIRS} {ref}')


def attach(endpoint, number, rid, attempt, section, label=True):
    """Replace any earlier receipt section of the incident body with this one, if the body still
    reports this run."""
    issue = api(f'{endpoint}/issues/{number}')
    body = issue['body'] or ''
    fields = json.loads(body.split('```json\n')[1].split('\n```')[0])
    if issue['user']['id'] != ACTIONS_BOT or (fields['run_id'], fields['attempt']) != (rid, attempt):
        raise ValueError('the incident issue no longer reports this run')
    new = body.split('\n' + HEADER)[0].rstrip('\n') + '\n\n' + section
    sp.check_output(['gh', 'api', '-X', 'PATCH', f'{endpoint}/issues/{number}', '--input', '-'],
                    input=json.dumps({'body': new}).encode())
    if api(f'{endpoint}/issues/{number}')['body'] != new:
        raise ValueError('issue read-back failed')
    if label:
        sp.check_output(['gh', 'api', '-X', 'POST', f'{endpoint}/issues/{number}/labels', '--input', '-'],
                        input=json.dumps({'labels': [LABEL]}).encode())


def main() -> None:
    # Taken out of the environment at once: no git, gh or openssl child process inherits them.
    signing, deploy = os.environ.pop('LUIGI_RECEIPT_KEY', ''), os.environ.pop('REPAIRS_DEPLOY_KEY', '')
    if (os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_REF'], int(os.environ['GITHUB_REPOSITORY_ID'])) != (
            CI, 'refs/heads/tools', CI_ID):
        raise SystemExit('Not the trusted controller.')
    endpoint = 'repos/' + CI
    run = trusted_run(endpoint)
    if not run or run['conclusion'] not in RED:
        return print('No receipt: this run is not red, or a rerun superseded it')
    mode = mode_of(run)
    if mode not in ('latest', 'broken'):
        return print(f'No receipt: a {mode} gate is not an incident Luigi repairs')
    rid, attempt = run['id'], run['run_attempt']
    facts, hints, checks = gather(endpoint, rid, attempt)
    number = int(os.environ['ISSUE'])
    issue = api(f'{endpoint}/issues/{number}')
    if issue['user']['id'] != ACTIONS_BOT or not (issue['body'] or '').startswith(marker_of(mode, facts) + '\n'):
        raise ValueError('not this run\'s incident issue')
    named = all(SHA.fullmatch(str(facts.get(k, ''))) for k in ('patch_sha', 'base')) and facts.get('patch')
    if 'prepare' in checks and named and SHA.fullmatch(str(facts.get('last_pick', ''))):
        failure, source = 'replay_conflict', 'repair'           # the replay stopped at this patch
    elif 'prepare' in checks and named and SHA.fullmatch(str(facts.get('tip', ''))):
        failure, source = 'gate_failure', 'repair'              # the queue checks refused the named patch
    elif 'prepare' in checks:
        return print('No receipt: the queue was refused before any patch was named')
    elif SHA.fullmatch(str(facts.get('tip', ''))):
        failure, source = 'gate_failure', 'candidate'
    else:
        return print('No receipt: no candidate was prepared')
    if not (signing and deploy):
        raise SystemExit('Environment reporter has no LUIGI_RECEIPT_KEY or REPAIRS_DEPLOY_KEY.')

    cfg = load_config()
    tmp = Path(os.environ['RUNNER_TEMP'])
    work = tmp / 'receipt-repo'
    work.mkdir()
    git = Git(work, env={'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1'})
    git('init', '-q', '--bare')
    git('config', 'core.hooksPath', os.devnull)
    base_tag, build = facts['base_tag'], facts['build']
    # Full history: the repairs repository accepts no shallow push, and only lacks what is new.
    git('fetch', '-q', '--no-tags', f'https://github.com/{cfg.dist}.git', f'refs/tags/{build}:refs/tags/{build}')
    git('fetch', '-q', '--no-tags', cfg.upstream_url, f'refs/tags/{base_tag}:refs/tags/{base_tag}')
    if (git('rev-parse', f'refs/tags/{base_tag}'), git('rev-parse', f'refs/tags/{build}')) != (
            facts.get('base_object'), facts.get('seed_object')) or git('rev-parse', base_tag + '^{commit}') != facts['base']:
        raise ValueError('release tags moved since the gate prepared its candidate')
    if failure == 'replay_conflict':
        if facts['last_pick'] != facts['base']:
            data = artifact(endpoint, rid, f'repair-{attempt}', 'repair.bundle', 200_000_000)
            if data is None:
                raise ValueError('the repair base bundle is missing')
            (tmp / 'repair.bundle').write_bytes(data)
            git('fetch', '-q', str(tmp / 'repair.bundle'), 'refs/heads/repair-base:refs/heads/repair-base')
            if git('rev-parse', 'refs/heads/repair-base') != facts['last_pick']:
                raise ValueError('the repair bundle does not hold the replay that stopped')
        if not git.ok('merge-base', '--is-ancestor', facts['patch_sha'], f'refs/tags/{build}'):
            raise ValueError('the conflicting patch is not part of the published build')
        patches = []
    else:
        ref = 'candidate' if source == 'candidate' else 'repair-base'
        data = artifact(endpoint, rid, f'{source}-{attempt}', f'{source}.bundle', 200_000_000)
        if data is None:
            raise ValueError(f'the {source} bundle is missing')
        (tmp / f'{source}.bundle').write_bytes(data)
        git('fetch', '-q', str(tmp / f'{source}.bundle'), f'refs/heads/{ref}:refs/heads/{ref}')
        if git('rev-parse', f'refs/heads/{ref}') != facts['tip']:
            raise ValueError('the bundle does not hold the prepared tip')
        patches = queue.patches(git, facts['base'], facts['tip'])
    picked = choose(git, failure, facts, hints, patches)
    if not picked:
        return print('No receipt: the failure does not name exactly one patch', checks, hints)
    base, patch = picked
    if not git.ok('merge-base', '--is-ancestor', facts['base'], base):
        raise ValueError('the repair base is not on the official release')
    said = queue.patches(git, patch + '^', patch)
    paths = queue.changed_files(git, patch + '^', patch)
    if len(said) != 1 or not said[0].slug or not 1 <= len(paths) <= 200 or not all(safe_path(p) for p in paths):
        raise ValueError('the named patch is not one well-formed patch commit')

    refs = {f'ci-base/{base}': base}
    if failure == 'gate_failure':
        refs[f'ci-patch/{patch}'] = patch               # exists only in the candidate
    publish(git, refs, secret_file('repairs-deploy-key', deploy))
    data = payload(v=1, issues_repo_id=CI_ID, issue=number, incident=incident_id(mode, base_tag, said[0].slug),
                   run_id=rid, run_attempt=attempt, controller_sha=run['head_sha'], base=base, patch=patch,
                   failure=failure, paths=paths, issued_at=int(time.time()))
    signature = sign(data, secret_file('receipt-key.pem', signing))
    what = 'no longer applies' if failure == 'replay_conflict' else 'fails the gate'
    section = (f'{HEADER}\n**Repair requested.** Patch `{said[0].slug}` {what}. Luigi may propose a one-commit repair '
               f'on `ci-base/{base}` in {REPAIRS}; the owner approves it by merging, and the next gate uses it.\n\n'
               + (f'The owner\'s negative control is not labelled: add `{LABEL}` to let Luigi drill on it.\n\n'
                  if mode == 'broken' else '')
               + block(data, signature) + '\n')
    # The owner's negative control proves the request path; Luigi works on it only if he labels it.
    attach(endpoint, number, rid, attempt, section, label=mode == 'latest')
    print(f'Signed repair request for {said[0].slug} ({failure}) on {endpoint}/issues/{number}'
          + (f', label {LABEL}' if mode == 'latest' else ', not labelled (negative control)'))


if __name__ == '__main__':
    try:
        main()
    finally:
        for name in ('receipt-key.pem', 'repairs-deploy-key'):
            path = Path(os.environ.get('RUNNER_TEMP', '/nonexistent')) / name
            if path.exists():
                path.unlink()
