"""Report a completed trusted run. Read bounded JSON as data; never unpack or run its files."""
import io
import json
import os
import re
import subprocess as sp
import zipfile

from .core import BUILD_TAG, STABLE_TAG, load_config, version_key
from .hosted import api, SHA
from .shadow_poll import build_base

TRUSTED = (100132710, 41898282)   # the owner; github-actions[bot]
RED = ('failure', 'timed_out')


def pages(endpoint, key=None):
    n = 1
    while True:
        data = api(f'{endpoint}{"&" if "?" in endpoint else "?"}per_page=100&page={n}')
        rows = data[key] if key else data
        yield from rows
        if len(rows) < 100: return
        n += 1


def incident_matches(repo, marker):
    owner, name = repo.split('/')
    query = '''query($owner:String!, $name:String!, $after:String){repository(owner:$owner,name:$name){
      issues(first:100,after:$after,orderBy:{field:CREATED_AT,direction:DESC}){
      nodes{number body author{login}} pageInfo{hasNextPage endCursor}}}}'''
    cursor = None
    while True:
        args = ['gh','api','graphql','-f','query='+query,'-f','owner='+owner,'-f','name='+name]
        if cursor: args += ['-f','after='+cursor]
        page = json.loads(sp.check_output(args))['data']['repository']['issues']
        for row in page['nodes']:
            if (row.get('body') or '').startswith(marker+'\n'):
                current = api(f"repos/{repo}/issues/{int(row['number'])}")
                if current['state'] == 'closed' and current.get('state_reason') == 'duplicate':
                    continue
                if current['user']['id'] == 41898282 and (current['body'] or '').startswith(marker+'\n'):
                    yield current
        if not page['pageInfo']['hasNextPage']: break
        cursor = page['pageInfo']['endCursor']


def first_red(endpoint, run):
    """Whether this failed gate is the first red outcome of its incident: the last earlier gate of
    the same releases that reached an outcome, on any controller revision, did not fail as well.
    Run history only; issue text and state are never consulted."""
    if run['run_attempt'] != 1:
        return False
    listing = endpoint + '/actions/workflows/shadow.yml/runs?branch=tools&event=workflow_dispatch&status=completed'
    for row in pages(listing, 'workflow_runs'):   # newest first
        if (row['run_number'] >= run['run_number'] or row['display_title'] != run['display_title']
                or row['actor']['id'] not in TRUSTED):
            continue
        if row['conclusion'] == 'success':
            return True
        if row['conclusion'] in RED:
            return False
    return True


def why(facts, checks, hints):
    """A few plain words for a lock screen, from job names and validated facts only."""
    if 'prepare' in checks:
        return f'patch {facts["patch"]} does not apply' if facts.get('patch') else 'the queue was refused'
    parts = [label + ' ' + ', '.join(c[len(label) + 2:-1] for c in checks if c.startswith(label + ' ('))
             for label in ('tests', 'rehearsals') if any(c.startswith(label + ' (') for c in checks)]
    text = ' + '.join(parts) or 'the gate did not complete'
    return text + (f' ({hints[0].rsplit("/", 1)[-1]})' if len(hints) == 1 else '')


def emit(**values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for name, value in values.items():
            if not re.fullmatch(r'[A-Za-z0-9 ()_.,:/+-]{1,200}', value):
                raise ValueError('invalid output')
            print(f'{name}={value}', file=out)


def alert(endpoint, run, mode, facts, checks, hints, link):
    """Ask the notification job for one phone alert: a new official release whose gate just turned
    red. A build already on that release, a re-run and a repeated failure stay silent. The owner's
    negative control is red by construction and publishes nothing: it asks for the notification
    test instead, which proves this path without a release."""
    if os.environ.get('ALERT') != '1' or run['conclusion'] not in RED:
        return
    if mode == 'broken' and run['actor']['id'] == TRUSTED[0]:
        return emit(alert='test')
    base, build, seed = (str(facts.get(k, '')) for k in ('base_tag', 'build', 'seed_object'))
    if (mode != 'latest' or not STABLE_TAG.fullmatch(base) or BUILD_TAG.fullmatch(base)
            or not BUILD_TAG.fullmatch(build) or not SHA.fullmatch(seed)):
        return
    if version_key(base) <= version_key(build_base(load_config().dist, build, seed)):
        return print('No alert:', build, 'is already built on', base)
    repaired = str(facts.get('repairs', ''))
    if repaired:
        # The gate tested a repair the owner approved (merged) and is still red: that is news, once
        # per set of repairs, even when the incident had alerted before.
        return emit(alert='red', base_tag=base, build=build, reason=why(facts, checks, hints)[:160], link=link,
                    repairs=repaired)
    if not first_red(endpoint, run):
        return print('No alert: not the first red gate of this incident')
    emit(alert='red', base_tag=base, build=build, reason=why(facts, checks, hints)[:160], link=link)


def trusted_run(endpoint):
    """The completed (or self-reporting) controller run named by SOURCE_RUN/SOURCE_ATTEMPT, or None
    when a rerun superseded it. Raises for anything that is not a trusted controller run."""
    run = api(endpoint+'/actions/runs/'+str(int(os.environ['SOURCE_RUN'])))
    attempt = int(os.environ['SOURCE_ATTEMPT']); rid = run['id']
    if run['run_attempt'] != attempt: return None  # superseded by a rerun
    local_verdict = (str(rid) == os.environ.get('GITHUB_RUN_ID') and run['path'] == '.github/workflows/shadow.yml'
                     and os.environ.get('VERDICT') in ('failure','cancelled','skipped'))
    if (run['head_branch'] != 'tools' or run['head_repository']['id'] != int(os.environ['GITHUB_REPOSITORY_ID'])
        or run['path'] not in ('.github/workflows/shadow.yml','.github/workflows/poll.yml')
        or run['event'] not in ('schedule','workflow_dispatch') or run['actor']['id'] not in TRUSTED
        or run['triggering_actor']['id'] not in TRUSTED or (run['status'] != 'completed' and not local_verdict)):
        raise ValueError('not a trusted controller run')
    if local_verdict and not run['conclusion']:   # the gate reporting on itself has no conclusion yet
        run['conclusion'] = os.environ['VERDICT']
    return run


def mode_of(run):
    return next((s for s in ('broken','fixture','latest','add') if run['display_title'].startswith('Shadow '+s)), 'poll')


def marker_of(mode, facts):
    return '<!-- shadow-incident:'+f'{mode}/{facts.get("base_tag","unresolved")}/{facts.get("build","unresolved")}'+' -->'


def gather(endpoint, rid, attempt):
    """(facts, failed test file hints, failed check names) of one run: bounded JSON from its own
    artifacts and job list, read as data."""
    facts = {}
    file_hints = set()
    artifacts = pages(endpoint+f'/actions/runs/{rid}/artifacts','artifacts')
    for a in artifacts:
        if re.fullmatch(rf'failed-{attempt}-\d+', a['name']) and a['size_in_bytes'] <= 8192:
            blob = sp.check_output(['gh','api',endpoint+f'/actions/artifacts/{a["id"]}/zip'])
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                if archive.namelist() == ['failed-files.json'] and archive.getinfo('failed-files.json').file_size <= 4096:
                    hints = json.loads(archive.read('failed-files.json'))
                    if isinstance(hints,list):
                        file_hints.update(p for p in hints[:12] if isinstance(p,str) and re.fullmatch(r'(?:tests|tests-js|apps|web|ui-tui)/[A-Za-z0-9._/-]{1,240}',p) and '..' not in p.split('/'))
        if a['name'] != f'incident-{attempt}' or a['size_in_bytes'] > 16384: continue
        blob = sp.check_output(['gh','api',endpoint+f'/actions/artifacts/{a["id"]}/zip'])
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            if archive.namelist() != ['incident.json'] or archive.getinfo('incident.json').file_size > 8192: continue
            data = json.loads(archive.read('incident.json'))
        for k in ('base','tip','patch_sha','last_pick','source','seed_object','base_object'):
            if SHA.fullmatch(str(data.get(k,''))): facts[k] = data[k]
        for k in ('patch','file','base_tag','build'):
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,255}',str(data.get(k,''))): facts[k] = data[k]
        if re.fullmatch(r'[1-9][0-9]{0,9}(\.[1-9][0-9]{0,9}){0,9}', str(data.get('repairs',''))): facts['repairs'] = data['repairs']
    jobs = list(pages(endpoint+f'/actions/runs/{rid}/attempts/{attempt}/jobs','jobs'))
    failed = [j for j in jobs if j['conclusion'] in ('failure','timed_out','cancelled','action_required')
              and j['name'] not in ('verdict', 'receipt')]
    checks = [j['name'] for j in failed if re.fullmatch(r'[A-Za-z0-9 ()_.,/-]{1,120}', j['name'])]
    return facts, sorted(file_hints), checks


def report():
    repo = os.environ['GITHUB_REPOSITORY']; endpoint = 'repos/'+repo
    run = trusted_run(endpoint)
    if not run or run['conclusion'] == 'success': return
    rid, attempt = run['id'], run['run_attempt']
    mode = mode_of(run)
    if mode == 'add':   # the owner's add gate: the owner reads the run; no issue, no alert, no repair request
        return print('No incident: an add gate reports to its dispatcher only')
    facts, hints, checks = gather(endpoint, rid, attempt)
    file_hints = set(hints)
    marker = marker_of(mode, facts)
    key = marker.removeprefix('<!-- shadow-incident:').removesuffix(' -->')
    fields = dict(schema=1, shadow=True, actionable=False, incident=key, repo_id=run['repository']['id'],
                  run_id=rid, attempt=attempt, controller=run['head_sha'], conclusion=run['conclusion'],
                  base=facts.get('base'), candidate=facts.get('tip'), last_successful_pick=facts.get('last_pick'),
                  patch=facts.get('patch'), patch_sha=facts.get('patch_sha'), source_sha=facts.get('source'),
                  failed_checks=checks or ['verdict'], file=facts.get('file') or next(iter(sorted(file_hints)),None),
                  failed_test_files=sorted(file_hints)[:32], run_url=run['html_url'])
    body=(marker+'\nWritten by the gate; nothing was released. When the failure names one patch, a repair request '
          'signed for Luigi follows below.\n\n```json\n'+json.dumps(fields,indent=2)+'\n```\n')
    issues = list(incident_matches(repo, marker))
    if len(issues)>1: raise ValueError('duplicate incident')
    payload = {'title':'Shadow gate: '+key, 'body':body}
    target=endpoint+'/issues'
    if issues:
        prior=json.loads(issues[0]['body'].split('```json\n')[1].split('\n```')[0]); payload['state']='open'
        # Already reported (the gate reports on itself before this workflow_run report): keep the
        # body, which may carry the gate's signed receipt by now.
        if (prior['run_id'],prior['attempt']) >= (rid,attempt): return
        target += '/'+str(issues[0]['number'])
    result=json.loads(sp.check_output(['gh','api','-X','PATCH' if issues else 'POST',target,'--input','-'],input=json.dumps(payload).encode()))
    if api(endpoint+'/issues/'+str(result['number']))['body']!=body: raise ValueError('issue read-back failed')
    print(result['html_url'])
    if os.environ.get('GITHUB_OUTPUT'):
        emit(issue=str(int(result['number'])))
    alert(endpoint, run, mode, facts, checks, sorted(file_hints), result['html_url'])


if __name__ == '__main__':
    report()
