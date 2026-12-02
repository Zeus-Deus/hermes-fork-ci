"""Report a completed trusted run. Read bounded JSON as data; never unpack or run its files."""
import io
import json
import os
import re
import subprocess as sp
import zipfile

from .hosted import api, SHA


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


def report():
    repo = os.environ['GITHUB_REPOSITORY']; endpoint = 'repos/'+repo
    run = api(endpoint+'/actions/runs/'+str(int(os.environ['SOURCE_RUN'])))
    attempt = int(os.environ['SOURCE_ATTEMPT']); rid = run['id']
    if run['run_attempt'] != attempt: return  # superseded by a rerun
    local_verdict = (str(rid) == os.environ.get('GITHUB_RUN_ID') and run['path'] == '.github/workflows/shadow.yml'
                     and os.environ.get('VERDICT') in ('failure','cancelled','skipped'))
    if (run['head_branch'] != 'tools' or run['head_repository']['id'] != int(os.environ['GITHUB_REPOSITORY_ID'])
        or run['path'] not in ('.github/workflows/shadow.yml','.github/workflows/poll.yml')
        or run['event'] not in ('schedule','workflow_dispatch') or run['actor']['id'] not in (100132710,41898282)
        or run['triggering_actor']['id'] not in (100132710,41898282) or (run['status'] != 'completed' and not local_verdict)):
        raise ValueError('not a trusted controller run')
    if run['conclusion'] == 'success': return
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
    jobs = list(pages(endpoint+f'/actions/runs/{rid}/attempts/{attempt}/jobs','jobs'))
    failed = [j for j in jobs if j['conclusion'] in ('failure','timed_out','cancelled','action_required') and j['name'] != 'verdict']
    checks = [j['name'] for j in failed if re.fullmatch(r'[A-Za-z0-9 ()_.,/-]{1,120}', j['name'])]
    mode = next((s for s in ('broken','fixture','latest') if run['display_title'].startswith('Shadow '+s)), 'poll')
    key = f'{mode}/{facts.get("base_tag","unresolved")}/{facts.get("build","unresolved")}'
    marker = '<!-- shadow-incident:'+key+' -->'
    fields = dict(schema=1, shadow=True, actionable=False, incident=key, repo_id=run['repository']['id'],
                  run_id=rid, attempt=attempt, controller=run['head_sha'], conclusion=run['conclusion'] or os.environ.get('VERDICT'),
                  base=facts.get('base'), candidate=facts.get('tip'), last_successful_pick=facts.get('last_pick'),
                  patch=facts.get('patch'), patch_sha=facts.get('patch_sha'), source_sha=facts.get('source'),
                  failed_checks=checks or ['verdict'], file=facts.get('file') or next(iter(sorted(file_hints)),None),
                  failed_test_files=sorted(file_hints)[:32], run_url=run['html_url'])
    body=marker+'\nShadow only. No release or repair requested.\n\n```json\n'+json.dumps(fields,indent=2)+'\n```\n'
    issues = list(incident_matches(repo, marker))
    if len(issues)>1: raise ValueError('duplicate incident')
    payload = {'title':'Shadow gate: '+key, 'body':body}
    target=endpoint+'/issues'
    if issues:
        prior=json.loads(issues[0]['body'].split('```json\n')[1].split('\n```')[0]); payload['state']='open'
        if (prior['run_id'],prior['attempt']) > (rid,attempt): return
        target += '/'+str(issues[0]['number'])
    result=json.loads(sp.check_output(['gh','api','-X','PATCH' if issues else 'POST',target,'--input','-'],input=json.dumps(payload).encode()))
    if api(endpoint+'/issues/'+str(result['number']))['body']!=body: raise ValueError('issue read-back failed')
    print(result['html_url'])


if __name__ == '__main__':
    report()
