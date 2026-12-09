"""Relay Luigi's acknowledgements to the owner's phone, and test again after an approved repair.

Luigi (the repair agent on an isolated box) has no route to the notification service. He leaves
fixed-template comments on the incident issue; the last line of each is a marker such as
`<!-- luigi:<repo id>#<issue>:opened:<pull request> -->`. This module reads only comments written by
luigi-fixer[bot] (numeric id), only that marker, and facts it reads again from GitHub itself: the
pull request in the repairs repository and the gate's own incident issue. Comment text is never
read for instructions and never forwarded.

- opened    -> one push "Luigi proposes a fix", tap opens the pull request
- escalated -> one push "Luigi gave up: <reason>", tap opens the incident issue
- merged    -> run the poll, which starts a gate when an owner-merged repair is newer than the last one

A relayed comment gets a rocket reaction from github-actions[bot]; that, plus the notification
service's idempotency key (the comment id), makes each push happen once.

    python3 -m hqlib.luigi_relay scan|ping|mark
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess as sp
import sys

from . import notify
from .hosted import api
from .shadow_report import pages

CI, CI_ID = 'Zeus-Deus/hermes-fork-ci', 1481063189
REPAIRS, REPAIRS_ID = 'Zeus-Deus/hermes-fork-repairs', 1483946395
LUIGI_BOT, ACTIONS_BOT = 364977143, 41898282
MARK = re.compile(rf'<!-- luigi:{CI_ID}#([1-9][0-9]{{0,9}}):(opened|escalated|merged):([A-Za-z0-9_:.-]{{1,80}}) -->')
TITLE = re.compile(r'Shadow gate: (latest|broken)/(v(?:0|[1-9]\d{0,2})\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))/(v0\.0\.[1-9]\d*)')
SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,60}')
REASONS = {
    'budget_exhausted': 'attempt budget used up',
    'no_change': 'found nothing to change',
    'base_unavailable': 'repair base not found',
    'patch_unavailable': 'failing patch not found',
    'missing_trailers': 'patch lacks its source lines',
    'foreign_push': 'someone else pushed to his branch',
    'branch_conflict': 'branch name taken',
    'base_branch_conflict': 'base branch name taken',
    'pr_mismatch': 'pull request mismatch',
    'stuck': 'the same step kept failing',
}
MAX_EVENTS = 5


def marker(body):
    lines = [line.strip() for line in (body or '').splitlines() if line.strip()]
    return MARK.fullmatch(lines[-1]) if lines else None


def relayed(comment) -> bool:
    if not (comment.get('reactions') or {}).get('rocket'):
        return False
    rows = api(f'repos/{CI}/issues/comments/{int(comment["id"])}/reactions?content=rocket&per_page=100')
    return any((r.get('user') or {}).get('id') == ACTIONS_BOT for r in rows)


def incident(number):
    """(base tag, failing patch name) of the gate's own incident issue, or None for any other issue."""
    issue = api(f'repos/{CI}/issues/{int(number)}')
    title = TITLE.fullmatch(issue.get('title') or '')
    if (issue['user']['id'] != ACTIONS_BOT or not title
            or not (issue.get('body') or '').startswith(f'<!-- shadow-incident:{title[1]}/{title[2]}/{title[3]} -->\n')):
        return None
    try:
        slug = json.loads(issue['body'].split('```json\n')[1].split('\n```')[0]).get('patch') or ''
    except (IndexError, ValueError, AttributeError):
        slug = ''
    return title[2], slug if SLUG.fullmatch(str(slug)) else 'a patch', issue['html_url']


def scan(now=None):
    """([events], regate) from Luigi's comments of the last two weeks."""
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=14)).strftime('%Y-%m-%dT%H:%M:%SZ')
    events, regate = [], False
    for comment in pages(f'repos/{CI}/issues/comments?since={since}&sort=created&direction=asc'):
        if (comment.get('user') or {}).get('id') != LUIGI_BOT:
            continue
        m = marker(comment.get('body'))
        if not m or not str(comment.get('issue_url', '')).endswith(f'/issues/{m[1]}'):
            continue
        kind, arg = m[2], m[3]
        if kind == 'merged':
            regate = True
            continue
        if len(events) >= MAX_EVENTS or relayed(comment):
            continue
        facts = incident(m[1])
        if not facts:
            continue                                    # an owner issue, not a CI incident: no push
        base_tag, slug, issue_url = facts
        event = {'comment': str(int(comment['id'])), 'base_tag': base_tag}
        if kind == 'opened':
            if not re.fullmatch(r'[1-9][0-9]{0,9}', arg):
                continue
            pr = api(f'repos/{REPAIRS}/pulls/{int(arg)}')
            if pr['user']['id'] != LUIGI_BOT or pr['base']['repo']['id'] != REPAIRS_ID:
                continue
            event.update(event='luigi-pr', link=pr['html_url'], patch=slug)
        else:
            code = arg.rsplit(':', 1)[-1]
            event.update(event='luigi-stop', link=issue_url, reason=REASONS.get(code, code.replace('_', ' ')))
        notify.compose(event['event'], event)           # refuse anything the notifier would refuse
        events.append(event)
    return events, regate


def output(**values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for name, value in values.items():
            if '\n' in value:
                raise ValueError('invalid output')
            print(f'{name}={value}', file=out)


def load_events():
    events = json.loads(os.environ.get('EVENTS') or '[]')
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        raise ValueError('invalid events')
    return events


def ping():
    failed = 0
    for event in load_events():
        body, key, url = notify.compose(event['event'], event)
        try:
            result = notify.send(body, key, url)
        except SystemExit as stop:
            failed += 1
            print(f'{event["event"]}: {stop}')
            continue
        print(f'{event["event"]}: {body}')
        print(f'HTTP {result["status"]}, accepted for {result["delivered"]} device(s)'
              + (', already sent' if result['duplicate'] else ''))
    if failed:
        raise SystemExit(f'{failed} notification(s) not accepted')


def mark():
    for event in load_events():
        comment = int(event['comment'])
        sp.check_output(['gh', 'api', '-X', 'POST', f'repos/{CI}/issues/comments/{comment}/reactions',
                         '-f', 'content=rocket'])
        print('Relayed Luigi comment', comment)


def main():
    cmd = sys.argv[1]
    if cmd == 'scan':
        events, regate = scan()
        for event in events:
            print('Relay:', event['event'], 'for', event['base_tag'], event['link'])
        print('Approved-repair check requested' if regate else 'No merged repair mentioned')
        output(events=json.dumps(events, separators=(',', ':')) if events else '', regate='1' if regate else '')
    elif cmd == 'ping':
        ping()
    elif cmd == 'mark':
        mark()
    else:
        raise SystemExit('unknown command')


if __name__ == '__main__':
    main()
