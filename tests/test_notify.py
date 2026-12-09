"""Owner notifications: one per outcome, well-formed text only, and the address never leaves the job."""
import contextlib
from email.message import Message
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from hqlib import notify, shadow_poll, shadow_report

SECRET = 'https://push.example/hooks/whk_do_not_print'
BASE = dict(base_tag='v0.23.7', build='v0.0.3')
BOT, OWNER = {'id': 41898282}, {'id': 100132710}


class Reply:
    def __init__(self, status=200, body=b'{"ok":true,"delivered":1}'):
        self.status, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit):
        return self.body[:limit]


class ComposeTest(unittest.TestCase):
    def test_the_three_outcomes_and_the_switch_on_test(self):
        self.assertEqual(notify.compose('test', {'run': '12-1'}),
                         ('Hermes fork notifications are on.', 'test/12-1', None))
        self.assertEqual(notify.compose('seen', BASE),
                         ('Hermes v0.23.7 is out, testing your fork', 'latest/v0.23.7/v0.0.3/seen', None))
        link = 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9'
        self.assertEqual(notify.compose('red', {**BASE, 'reason': 'tests 7', 'link': link}),
                         ('Fork for v0.23.7 failed checks: tests 7', 'latest/v0.23.7/v0.0.3/red', link))
        self.assertEqual(notify.compose('ready', {**BASE, 'tag': 'v0.0.4', 'patches': '33'}),
                         ('Fork v0.0.4 ready (Hermes v0.23.7 + 33 fixes). Press Update all instances.',
                          'latest/v0.23.7/v0.0.3/ready', 'https://github.com/Zeus-Deus/hermes-fork/releases/tag/v0.0.4'))

    def test_one_key_per_incident_and_outcome(self):
        link = 'https://github.com/Zeus-Deus/hermes-fork-ci/actions/runs/5'
        keys = {notify.compose(event, {**BASE, 'tag': 'v0.0.4', 'patches': '1', 'reason': text, 'link': link})[1]
                for event in ('seen', 'red', 'publish-failed', 'ready') for text in ('a', 'b')}
        self.assertEqual(len(keys), 4)

    def test_a_green_gate_that_published_nothing_says_so_once_per_gate(self):
        link = 'https://github.com/Zeus-Deus/hermes-fork-ci/actions/runs/7'
        facts = dict(gate='48183346222', link=link, reason='v0.0.4 is already built on v1.0.0')
        self.assertEqual(notify.compose('not-published', {**facts, 'base_tag': 'v1.0.0', 'build': 'v0.0.4'}),
                         ('Fork tests for Hermes v1.0.0 passed, but nothing was published: v0.0.4 is already built on v1.0.0',
                          'gate/48183346222/not-published', link))
        # A publish job displaced before it read the gate has no release names.
        self.assertEqual(notify.compose('not-published', {**facts, 'reason': 'the publish job did not finish'})[:2],
                         ('Fork tests passed, but nothing was published: the publish job did not finish',
                          'gate/48183346222/not-published'))
        self.assertEqual(notify.compose('not-published', {**facts, 'reason': 'other'})[1], 'gate/48183346222/not-published')
        for change in [dict(gate=''), dict(gate='0'), dict(gate='12x'), dict(link='https://example.org/actions/runs/7')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                notify.compose('not-published', {**facts, **change})

    def test_malformed_facts_are_refused(self):
        link = 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9'
        for event, facts in [('seen', {**BASE, 'base_tag': 'v0.0.9'}), ('seen', {**BASE, 'base_tag': 'v1.2.3\nx'}),
                             ('seen', {**BASE, 'build': 'v0.23.6'}), ('red', {**BASE, 'link': link + '/../x'}),
                             ('red', {**BASE, 'link': 'https://example.org/issues/9'}), ('test', {'run': '1'}),
                             ('ready', {**BASE, 'tag': 'v1.0.0', 'patches': '3'}),
                             ('ready', {**BASE, 'tag': 'v0.0.4', 'patches': '0'}), ('other', BASE)]:
            with self.subTest(event=event, facts=facts), self.assertRaises(ValueError):
                notify.compose(event, facts)

    def test_reason_is_one_bounded_plain_line(self):
        text = notify.short('tests 3\n::set-output name=x::`$(id)` <b>' + 'y' * 200)
        self.assertLessEqual(len(text), 80)
        self.assertRegex(text, r'^[A-Za-z0-9 ()_.,/+-]+$')
        self.assertEqual(notify.short('\n'), 'see the run')


class SendTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'HARK_WEBHOOK_URL': SECRET})
        env.start()
        self.addCleanup(env.stop)

    def test_posts_only_the_event_fields_with_the_key(self):
        seen = []

        def opener(request, timeout):
            seen.append(request)
            return Reply()
        result = notify.send('hello', 'latest/v0.23.7/v0.0.3/seen', opener=opener)
        self.assertEqual(result, {'status': 200, 'duplicate': False, 'delivered': 1})
        self.assertEqual((seen[0].full_url, seen[0].get_method()), (SECRET, 'POST'))
        self.assertEqual(json.loads(seen[0].data), {'body': 'hello'})
        self.assertEqual(seen[0].get_header('Idempotency-key'), 'latest/v0.23.7/v0.0.3/seen')
        notify.send('hello', 'k', 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9', opener=opener)
        self.assertEqual(json.loads(seen[1].data), {'body': 'hello', 'url': 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9'})

    def test_replay_and_conflict_count_as_already_sent(self):
        replay = notify.send('x', 'k', opener=lambda r, timeout: Reply(200, b'{"ok":true,"idempotent":true,"delivered":1}'))
        self.assertTrue(replay['duplicate'])

        def conflict(request, timeout):
            raise urllib.error.HTTPError(SECRET, 409, 'Conflict', Message(), None)
        self.assertEqual(notify.send('x', 'k', opener=conflict), {'status': 409, 'duplicate': True, 'delivered': 0})

    def test_retries_then_fails_without_revealing_the_address(self):
        calls, sleeps = [], []

        def broken(request, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.URLError(f'cannot reach {SECRET}')
            raise urllib.error.HTTPError(SECRET, 503, 'Unavailable', Message(), None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), self.assertRaises(SystemExit) as stop:
            notify.send('x', 'k', opener=broken, sleep=sleeps.append)
        self.assertEqual((len(calls), sleeps), (4, [5, 20, 60]))
        self.assertNotIn('whk_', out.getvalue() + str(stop.exception))
        self.assertIn('HTTP 503', str(stop.exception))

    def test_client_errors_are_not_retried_and_a_missing_address_stops(self):
        calls = []

        def unknown(request, timeout):
            calls.append(1)
            raise urllib.error.HTTPError(SECRET, 404, 'Not Found', Message(), None)
        with self.assertRaises(SystemExit):
            notify.send('x', 'k', opener=unknown, sleep=self.fail)
        self.assertEqual(len(calls), 1)
        with patch.dict(os.environ, {'HARK_WEBHOOK_URL': ''}), self.assertRaises(SystemExit):
            notify.send('x', 'k', opener=self.fail)

    def test_main_prints_the_text_never_the_address_and_requires_a_device_for_the_test(self):
        for delivered, ok in ((1, True), (0, False)):
            out = io.StringIO()
            reply = Reply(200, json.dumps({'ok': True, 'delivered': delivered}).encode())
            with patch.dict(os.environ, {'EVENT': 'test', 'RUN': '7-1'}), contextlib.redirect_stdout(out), \
                 patch.object(notify.urllib.request, 'urlopen', return_value=reply):
                if ok:
                    notify.main()
                else:
                    with self.assertRaises(SystemExit):
                        notify.main()
            self.assertIn('Hermes fork notifications are on.', out.getvalue())
            self.assertNotIn('whk_', out.getvalue())


def tag(message):
    return {'tag': 'v0.0.3', 'object': {'type': 'commit'}, 'message': message}


class PollTest(unittest.TestCase):
    def run_poll(self, official, runs, base_line='Base: v0.23.6 ' + 'a' * 40, approved=None):
        releases = {'repos/NousResearch/hermes-agent/releases/latest': official, 'repos/Zeus-Deus/hermes-fork/releases/latest': 'v0.0.3'}

        def api(path):
            if path in releases:
                return {'tag_name': releases[path], 'draft': False, 'prerelease': False}
            if '/git/ref/tags/' in path:
                return {'object': {'type': 'tag', 'sha': ('b' if 'NousResearch' in path else 'c') * 40}}
            if '/git/tags/' in path:
                return tag('Hermes\n\n' + base_line + '\n')
            return {'workflow_runs': runs}
        with tempfile.NamedTemporaryFile('r') as out, \
             patch.dict(os.environ, {'GITHUB_REPOSITORY': 'Zeus-Deus/hermes-fork-ci', 'GITHUB_SHA': 'd' * 40, 'GITHUB_OUTPUT': out.name}), \
             patch.object(shadow_poll, 'api', side_effect=api), patch('hqlib.hosted.api', side_effect=api), \
             patch.object(shadow_poll, 'approved_since', return_value=approved), \
             patch.object(shadow_poll.sp, 'run') as dispatch, contextlib.redirect_stdout(io.StringIO()):
            shadow_poll.main()
            return dispatch.call_count, out.read()

    def title(self, base, sha='d' * 40):
        return {'display_title': f'Shadow latest {base}/{"b" * 40}/v0.0.3/{"c" * 40}', 'head_sha': sha}

    def test_a_build_on_the_latest_official_release_is_not_tested_again(self):
        for official in ('v0.23.6', 'v0.23.5'):
            self.assertEqual(self.run_poll(official, []), (0, ''))

    def test_first_gate_for_a_new_official_release_announces_it_once(self):
        self.assertEqual(self.run_poll('v0.23.7', [self.title('v0.23.6')]), (1, 'seen=v0.23.7\nbuild=v0.0.3\n'))
        # A new controller revision tests again, silently; the same revision does nothing.
        self.assertEqual(self.run_poll('v0.23.7', [self.title('v0.23.7', 'e' * 40)]), (1, ''))
        self.assertEqual(self.run_poll('v0.23.7', [self.title('v0.23.7')]), (0, ''))
        # ...unless the owner merged a Luigi repair for this incident after the last gate.
        self.assertEqual(self.run_poll('v0.23.7', [self.title('v0.23.7')], approved=4), (1, ''))

    def test_a_build_tag_without_one_valid_base_stops_the_poll(self):
        for line in ('', 'Base: v0.23.6', 'Base: v0.0.2 ' + 'a' * 40, 'Base: v0.23.6 short',
                     'Base: v0.23.6 ' + 'a' * 40 + '\nBase: v0.23.5 ' + 'a' * 40):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.run_poll('v0.23.7', [], base_line=line)


class AlertTest(unittest.TestCase):
    RUN = {'run_attempt': 1, 'run_number': 50, 'display_title': 'Shadow latest pin', 'conclusion': 'failure', 'actor': BOT}
    FACTS = {'base_tag': 'v0.23.7', 'build': 'v0.0.3', 'seed_object': 'c' * 40}

    def earlier(self, *conclusions, **fields):
        return [{'run_number': 49 - i, 'display_title': 'Shadow latest pin', 'actor': BOT, 'conclusion': c, **fields}
                for i, c in enumerate(conclusions)]

    def test_only_the_first_red_gate_of_an_incident_alerts(self):
        for rows, expected in [([], True), (self.earlier('failure'), False), (self.earlier('timed_out'), False),
                               (self.earlier('success', 'failure'), True), (self.earlier('cancelled', 'failure'), False),
                               (self.earlier('cancelled'), True), (self.earlier('failure', display_title='Shadow latest other'), True),
                               (self.earlier('failure', actor={'id': 1}), True), (self.earlier('failure', run_number=51), True)]:
            with self.subTest(rows=rows), patch.object(shadow_report, 'pages', return_value=iter(rows)):
                self.assertIs(shadow_report.first_red('repos/x', self.RUN), expected)
        with patch.object(shadow_report, 'pages', side_effect=AssertionError):
            self.assertFalse(shadow_report.first_red('repos/x', {**self.RUN, 'run_attempt': 2}))

    def test_reason_names_the_failed_part(self):
        why = shadow_report.why
        self.assertEqual(why({'patch': 'cli-footer'}, ['prepare'], []), 'patch cli-footer does not apply')
        self.assertEqual(why({}, ['prepare'], []), 'the queue was refused')
        self.assertEqual(why({}, ['tests (3)', 'tests (patch)', 'rehearsals (lc-c-cli)'], ['tests/a/test_x.py']),
                         'tests 3, patch + rehearsals lc-c-cli (test_x.py)')
        self.assertEqual(why({}, ['verdict'], ['a.py', 'b.py']), 'the gate did not complete')

    def alert(self, run=None, mode='latest', facts=None, base='v0.23.6', first=True, env='1'):
        with tempfile.NamedTemporaryFile('r') as out, \
             patch.dict(os.environ, {'GITHUB_OUTPUT': out.name, 'ALERT': env}), \
             patch.object(shadow_report, 'build_base', return_value=base), \
             patch.object(shadow_report, 'first_red', return_value=first):
            shadow_report.alert('repos/x', run or self.RUN, mode, facts or self.FACTS, ['tests (7)'], [],
                                'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9')
            return out.read()

    def test_alert_facts_pass_the_notifier(self):
        values = dict(line.split('=', 1) for line in self.alert().splitlines())
        event = values.pop('alert')
        self.assertEqual(event, 'red')
        self.assertEqual(notify.compose(event, values)[0], 'Fork for v0.23.7 failed checks: tests 7')

    def test_the_owners_negative_control_asks_for_the_test_message_only(self):
        owner = {**self.RUN, 'actor': OWNER}
        self.assertEqual(self.alert(run=owner, mode='broken'), 'alert=test\n')
        self.assertEqual(notify.compose('test', {'run': '48146267624-1'})[0], 'Hermes fork notifications are on.')
        for case in [dict(mode='broken'), dict(run=owner, mode='broken', env=''),
                     dict(run={**owner, 'conclusion': 'cancelled'}, mode='broken')]:
            with self.subTest(case=case):
                self.assertEqual(self.alert(**case), '')

    def test_a_gate_reporting_on_itself_alerts_with_its_verdict(self):
        """A gate the poll dispatched raises no workflow_run event: its own incident job is the
        only one that can ask for the alert, while the run still has no conclusion."""
        repo = {'id': 7}
        run = dict(id=50, run_attempt=1, run_number=50, head_branch='tools', head_repository=repo, repository=repo,
                   path='.github/workflows/shadow.yml', event='workflow_dispatch', actor=BOT, triggering_actor=BOT,
                   status='in_progress', conclusion=None, head_sha='d' * 40, display_title='Shadow latest pin',
                   html_url='https://github.com/Zeus-Deus/hermes-fork-ci/actions/runs/50')
        issue = {'number': 9, 'html_url': 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9'}
        written = {}

        def api(path):
            return {**issue, **written} if '/issues/' in path else dict(run)

        def post(args, input=None, **_):
            written.update(body=json.loads(input)['body'])
            return json.dumps(issue).encode()

        env = {'GITHUB_REPOSITORY': 'Zeus-Deus/hermes-fork-ci', 'GITHUB_REPOSITORY_ID': '7', 'SOURCE_RUN': '50',
               'SOURCE_ATTEMPT': '1', 'GITHUB_RUN_ID': '50', 'VERDICT': 'failure', 'ALERT': '1'}
        for verdict, expected in [('failure', 'failure'), ('cancelled', 'cancelled')]:
            with self.subTest(verdict=verdict), patch.dict(os.environ, {**env, 'VERDICT': verdict}), \
                 patch.object(shadow_report, 'api', side_effect=api), \
                 patch.object(shadow_report, 'pages', return_value=iter(())), \
                 patch.object(shadow_report, 'incident_matches', return_value=iter(())), \
                 patch.object(shadow_report.sp, 'check_output', side_effect=post), \
                 patch.object(shadow_report, 'alert') as alert, contextlib.redirect_stdout(io.StringIO()):
                shadow_report.report()
                self.assertEqual(alert.call_args.args[1]['conclusion'], expected)
                self.assertEqual(alert.call_args.args[6], issue['html_url'])
        # Another run's unfinished state is never reported, whatever verdict the environment claims.
        with patch.dict(os.environ, {**env, 'GITHUB_RUN_ID': '51'}), patch.object(shadow_report, 'api', side_effect=api), \
             self.assertRaises(ValueError):
            shadow_report.report()

    def test_silent_cases(self):
        for case in [dict(env=''), dict(mode='fixture'), dict(mode='poll'), dict(base='v0.23.7'), dict(first=False),
                     dict(run={**self.RUN, 'conclusion': 'cancelled'}), dict(facts={**self.FACTS, 'base_tag': 'unresolved'}),
                     dict(facts={k: v for k, v in self.FACTS.items() if k != 'seed_object'})]:
            with self.subTest(case=case):
                self.assertEqual(self.alert(**case), '')


if __name__ == '__main__':
    unittest.main()
