"""One phone notification per outcome, through the owner's Hark webhook service.

The webhook URL is a credential. Only the `notify` environment holds it; this module reads it
from the environment and never prints, logs or echoes it, or any text a server sent back.
Only the event's own body (and a tap URL) is posted: title and image are service defaults.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

from .core import BUILD_TAG, STABLE_TAG

RELEASES = 'https://github.com/Zeus-Deus/hermes-fork/releases/tag/'
LINK = re.compile(r'https://github\.com/Zeus-Deus/hermes-fork-ci/(?:issues|actions/runs)/[1-9]\d{0,19}')
REPAIR_PR = re.compile(r'https://github\.com/Zeus-Deus/hermes-fork-repairs/pull/[1-9]\d{0,9}')
REPAIRS = re.compile(r'[1-9]\d{0,9}(?:\.[1-9]\d{0,9}){0,9}')
UNSAFE = re.compile(r'[^A-Za-z0-9 ()_.,/+-]')
RETRY_AFTER = (5, 20, 60)


def short(text) -> str:
    """A reason fit for a lock screen: one line, plain characters, bounded."""
    return ' '.join(UNSAFE.sub(' ', str(text)).split())[:80].strip() or 'see the run'


def compose(event: str, facts: dict) -> tuple[str, str, str | None]:
    """(body, idempotency key, tap URL) for one outcome of one incident. Refuses malformed facts."""
    if event == 'test':
        if not re.fullmatch(r'[1-9]\d{0,19}-[1-9]\d{0,3}', facts.get('run', '')):
            raise ValueError('invalid run')
        return 'Hermes fork notifications are on.', 'test/' + facts['run'], None
    if event in ('luigi-pr', 'luigi-stop'):
        return luigi(event, facts)
    if event == 'not-published':
        return held(facts)
    base, build = facts.get('base_tag', ''), facts.get('build', '')
    if not STABLE_TAG.fullmatch(base) or BUILD_TAG.fullmatch(base) or not BUILD_TAG.fullmatch(build):
        raise ValueError('invalid release names')
    key = f'latest/{base}/{build}/{event}'     # the incident, then its outcome
    if event == 'seen':
        return f'Hermes {base} is out, testing your fork', key, None
    if event in ('red', 'publish-failed'):
        link = facts.get('link', '')
        if not LINK.fullmatch(link):
            raise ValueError('invalid link')
        repairs = facts.get('repairs', '')
        if repairs and event == 'red':
            if not REPAIRS.fullmatch(repairs):
                raise ValueError('invalid repairs')
            return (f'Fork for {base} still fails after the approved repair: {short(facts.get("reason", ""))}',
                    f'{key}/repair-{repairs}', link)
        return f'Fork for {base} failed checks: {short(facts.get("reason", ""))}', key, link
    if event == 'ready':
        tag, count = facts.get('tag', ''), facts.get('patches', '')
        if not BUILD_TAG.fullmatch(tag) or not re.fullmatch(r'[1-9]\d{0,3}', count):
            raise ValueError('invalid build')
        fixes = 'fix' if count == '1' else 'fixes'
        return f'Fork {tag} ready (Hermes {base} + {count} {fixes}). Press Update all instances.', key, RELEASES + tag
    raise ValueError('unknown event')


def held(facts: dict) -> tuple[str, str, str]:
    """A green gate that did not end in a release: one push per gate run, whoever noticed first (the
    gate when it could not start the publisher, else the publisher). The release names are optional:
    a publish job that never started has not read them."""
    gate, link = facts.get('gate', ''), facts.get('link', '')
    if not re.fullmatch(r'[1-9]\d{0,19}', gate) or not LINK.fullmatch(link):
        raise ValueError('invalid gate run')
    base, build = facts.get('base_tag', ''), facts.get('build', '')
    named = STABLE_TAG.fullmatch(base) and not BUILD_TAG.fullmatch(base) and BUILD_TAG.fullmatch(build)
    what = f'Fork tests for Hermes {base} passed' if named else 'Fork tests passed'
    return f'{what}, but nothing was published: {short(facts.get("reason", ""))}', f'gate/{gate}/not-published', link


def luigi(event: str, facts: dict) -> tuple[str, str, str]:
    """Luigi (the repair agent) opened a repair for an incident, or gave up on one. One push per
    Luigi comment: the key is that comment's id."""
    comment, base, link = facts.get('comment', ''), facts.get('base_tag', ''), facts.get('link', '')
    if not re.fullmatch(r'[1-9]\d{0,19}', comment) or not STABLE_TAG.fullmatch(base) or BUILD_TAG.fullmatch(base):
        raise ValueError('invalid Luigi event')
    if event == 'luigi-pr':
        if not REPAIR_PR.fullmatch(link):
            raise ValueError('invalid link')
        return (f'Luigi proposes a fix for your fork on Hermes {base} ({short(facts.get("patch", ""))}). '
                'Review it; merging it tests and releases the fork.', f'luigi/{comment}', link)
    if not LINK.fullmatch(link):
        raise ValueError('invalid link')
    return f'Luigi gave up on the fork for Hermes {base}: {short(facts.get("reason", ""))}', f'luigi/{comment}', link


def send(body: str, key: str, url: str | None = None, *, opener=None, sleep=time.sleep) -> dict:
    """POST once (retrying only transport, 429 and 5xx). The key makes a retry or a re-run safe:
    the service replays the first result, and answers 409 when the same key carries other text."""
    target = os.environ.get('HARK_WEBHOOK_URL', '')
    if not re.fullmatch(r'https://\S{8,2000}', target):
        raise SystemExit('The notification service is not configured for this job.')
    payload = {'body': body, **({'url': url} if url else {})}
    request = urllib.request.Request(
        target, data=json.dumps(payload).encode(), method='POST',
        headers={'Content-Type': 'application/json', 'Idempotency-Key': key, 'User-Agent': 'hermes-fork-ci'})
    status = 0
    for pause in (*RETRY_AFTER, None):
        data = b''
        try:
            with (opener or urllib.request.urlopen)(request, timeout=30) as reply:
                status, data = reply.status, reply.read(65536)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
        except Exception:   # noqa: BLE001 - the text of a transport error can quote the address
            status = 0
        if status == 409:
            return {'status': 409, 'duplicate': True, 'delivered': 0}
        if status in (200, 201, 202):
            try:
                reply = json.loads(data)
            except ValueError:
                reply = {}
            reply = reply if isinstance(reply, dict) else {}
            delivered = reply.get('delivered')
            return {'status': status, 'duplicate': reply.get('idempotent') is True,
                    'delivered': delivered if type(delivered) is int else 0}
        if pause is None or not (status in (0, 429) or status >= 500):
            break
        sleep(pause)
    raise SystemExit(f'The notification was not accepted (HTTP {status or "transport error"}).')


def main() -> None:
    event = os.environ['EVENT']
    names = ('run', 'gate', 'base_tag', 'build', 'tag', 'patches', 'reason', 'link', 'repairs')
    body, key, url = compose(event, {name: os.environ.get(name.upper(), '') for name in names})
    result = send(body, key, url)
    print(f'{event}: {body}')
    print(f'HTTP {result["status"]}, accepted for {result["delivered"]} device(s)'
          + (', already sent for this outcome' if result['duplicate'] else ''))
    if event == 'test' and (result['duplicate'] or result['delivered'] < 1):
        raise SystemExit('The test notification reached no device.')


if __name__ == '__main__':
    main()
