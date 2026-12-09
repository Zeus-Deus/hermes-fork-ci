"""The CI side of Luigi's lane: repair requests, approved repairs in the replay, the relay, the pushes.

Run: python3 -m unittest discover -s tests   (stdlib, git and openssl; no network)
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hqlib import luigi_receipt, luigi_relay, notify, queue, repairs, shadow_poll, shadow_report
from hqlib.core import Git, Stop

GIT_ENV = {'GIT_AUTHOR_NAME': 'Dev', 'GIT_AUTHOR_EMAIL': 'dev@example.org', 'GIT_COMMITTER_NAME': 'Dev',
           'GIT_COMMITTER_EMAIL': 'dev@example.org', 'GIT_AUTHOR_DATE': '1700000000 +0000',
           'GIT_COMMITTER_DATE': '1700000000 +0000', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
TRAILERS = 'Fork-Patch: {slug}\nFork-Source: #123 ' + 'a' * 40 + '\nFork-Test: red\n'
LUIGI, OWNER, ACTIONS = repairs.LUIGI_BOT, repairs.OWNER, 41898282


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class Repo:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True)
        self.git = Git(self.path, env=GIT_ENV)
        self.git('init', '-q', '-b', 'main')

    def commit(self, files, message):
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')


class ApprovedRepairs(unittest.TestCase):
    """The owner's merge of Luigi's pull request is the approval; only an exact fit is used."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.src = Repo(root / 'src')
        self.old = self.src.commit({'app.py': 'one\ntwo\n', 'other.py': 'x\n'}, 'official 1')
        self.patch_sha = self.src.commit({'app.py': 'one\nTWO\n', 'tests/test_app.py': 'ok\n'},
                                         'fix: two\n\n' + TRAILERS.format(slug='two'))
        self.src.git('checkout', '-q', '--detach', self.old)
        self.new = self.src.commit({'app.py': 'ONE\ntwo\n'}, 'official 2')
        self.published = queue.patches(self.src.git, self.old, self.patch_sha)[0]
        # Luigi's repair, on the base the controller published, in the repairs repository.
        self.remote = Repo(root / 'repairs')
        self.remote.git('fetch', '-q', str(self.src.path), self.new)
        self.remote.git('checkout', '-q', '--detach', self.new)
        message = self.src.git('show', '-s', '--format=%B', self.patch_sha)
        self.fix_sha = self.remote.commit({'app.py': 'ONE\nTWO\n', 'tests/test_app.py': 'ok\n'}, message)
        self.remote.git('branch', 'luigi/job', self.fix_sha)
        self._patch(repairs, 'REPAIRS_URL', 'file://' + str(self.remote.path))

    def _patch(self, obj, name, value):
        p = patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def pull(self, number=4, **over):
        pr = {'number': number, 'merged': True, 'merged_at': '2026-12-09T10:00:00Z', 'merged_by': {'id': OWNER},
              'user': {'id': LUIGI}, 'head': {'sha': self.fix_sha, 'repo': {'id': repairs.REPAIRS_ID}},
              'base': {'repo': {'id': repairs.REPAIRS_ID}},
              'body': 'Repair.\n\n```text\n<!-- luigi:1481063189#9:pr -->\n```\nFooter\n<!-- luigi:1481063189#8:pr -->'}
        pr.update(over)
        return pr

    def approved(self, *prs):
        def api(path):
            if '?' in path:
                return [{**p, 'merged': None, 'merged_by': None} for p in prs]
            return next(p for p in prs if path.endswith(f'/pulls/{p["number"]}'))
        with patch('hqlib.hosted.api', side_effect=api):
            return repairs.approved()

    def test_only_owner_merged_luigi_pulls_count_and_the_marker_is_the_last_line(self):
        found = self.approved(self.pull(), self.pull(5, merged_by={'id': 777}), self.pull(6, user={'id': 777}),
                              self.pull(7, merged_at=None, merged=False),
                              self.pull(8, base={'repo': {'id': 1}}))
        self.assertEqual([(f.number, f.issue) for f in found], [(4, 8)])
        self.assertIsNone(repairs.issue_of('x\n<!-- luigi:1481063189#8:pr -->\nmore'))

    def test_an_exact_fit_replaces_the_patch_and_keeps_its_identity(self):
        g = self.src.git
        g('checkout', '-q', '--detach', self.new)
        table = repairs.load(g, [repairs.Repair(4, self.fix_sha, 'x', 8)], Path(self.tmp.name))
        fix = repairs.find(table, g, self.published)
        self.assertIsNotNone(fix)
        with contextlib.redirect_stdout(io.StringIO()):
            repairs.apply(g, self.published, fix)
        self.assertEqual(g('rev-parse', 'HEAD^{tree}'), self.remote.git('rev-parse', self.fix_sha + '^{tree}'))
        said = queue.patches(g, self.new, 'HEAD')[0]
        self.assertEqual((said.slug, said.sources, said.test), ('two', self.published.sources, 'red'))
        self.assertEqual(g('show', '-s', '--format=%an %cn', 'HEAD'), 'Dev Dev')

    def test_anything_but_an_exact_fit_is_ignored_or_refused(self):
        g = self.src.git
        g('checkout', '-q', '--detach', self.old)                       # another tree before the patch
        table = repairs.load(g, [repairs.Repair(4, self.fix_sha, 'x', 8)], Path(self.tmp.name))
        self.assertIsNone(repairs.find(table, g, self.published))
        self.assertIsNone(repairs.find({}, g, self.published))
        # A repair that touches a file the patch never touched is refused outright.
        self.remote.git('checkout', '-q', '--detach', self.new)
        wide = self.remote.commit({'app.py': 'ONE\nTWO\n', 'other.py': 'y\n'},
                                  self.src.git('show', '-s', '--format=%B', self.patch_sha))
        self.remote.git('branch', 'luigi/wide', wide)
        g('checkout', '-q', '--detach', self.new)
        table = repairs.load(g, [repairs.Repair(5, wide, 'x', 8)], Path(self.tmp.name))
        with self.assertRaisesRegex(Stop, 'touches files the patch never did'):
            repairs.apply(g, self.published, repairs.find(table, g, self.published))
        # A renamed patch does not match at all.
        self.remote.git('checkout', '-q', '--detach', self.new)
        renamed = self.remote.commit({'app.py': 'ONE\nTWO\n'}, 'fix: two\n\n' + TRAILERS.format(slug='other'))
        self.remote.git('branch', 'luigi/renamed', renamed)
        table = repairs.load(g, [repairs.Repair(6, renamed, 'x', 8)], Path(self.tmp.name))
        self.assertIsNone(repairs.find(table, g, self.published))


class Receipt(unittest.TestCase):
    def test_payload_has_exactly_the_fields_luigi_parses_and_a_verifiable_signature(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNER_TEMP': tmp}):
            key = Path(tmp) / 'k.pem'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'ed25519', '-out', key], check=True, capture_output=True)
            data = luigi_receipt.payload(v=1, issues_repo_id=1481063189, issue=8, incident='v1.0.1-two', run_id=5,
                                         run_attempt=1, controller_sha='c' * 40, base='b' * 40, patch='d' * 40,
                                         failure='replay_conflict', paths=['app.py'], issued_at=1700000000)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                signature = luigi_receipt.sign(data, key)
            self.assertIn('BEGIN PUBLIC KEY', out.getvalue())
            text = luigi_receipt.block(data, signature)
            encoded, sig = text.split('\n')[1].split('.')
            self.assertEqual(unb64(encoded), data)
            self.assertEqual(len(unb64(sig)), 64)
            with self.assertRaises(ValueError):
                luigi_receipt.payload(v=1)

    def test_incident_ids_fit_luigis_pattern(self):
        self.assertEqual(luigi_receipt.incident_id('latest', 'v1.0.1', 'goals-resume-blocked'), 'v1.0.1-goals-resume-blocked')
        self.assertEqual(luigi_receipt.incident_id('broken', 'v0.23.5', 'x'), 'broken-v0.23.5-x')
        self.assertLessEqual(len(luigi_receipt.incident_id('latest', 'v1.0.1', 'a' * 90)), 64)

    def test_a_gate_failure_names_a_patch_only_when_every_failed_file_is_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp) / 'r')
            base = repo.commit({'a.py': '1\n'}, 'official')
            one = repo.commit({'tests/test_one.py': '1\n', 'one.py': '1\n'}, 'one\n\n' + TRAILERS.format(slug='one'))
            two = repo.commit({'tests/test_two.py': '1\n'}, 'two\n\n' + TRAILERS.format(slug='two'))
            patches = queue.patches(repo.git, base, two)
            choose = lambda hints, **facts: luigi_receipt.choose(repo.git, 'gate_failure', facts, hints, patches)
            self.assertEqual(choose(['tests/test_one.py']), (base, one))
            self.assertEqual(choose(['tests/test_two.py']), (one, two))
            self.assertIsNone(choose(['tests/test_one.py', 'tests/test_two.py']))
            self.assertIsNone(choose(['tests/test_one.py', 'tests/test_official.py']))
            self.assertIsNone(choose([]))
            self.assertEqual(choose([], patch_sha=two), (one, two))           # the negative control names its own
            self.assertEqual(luigi_receipt.choose(repo.git, 'replay_conflict', {'last_pick': one, 'patch_sha': two}, [], []),
                             (one, two))

    def test_paths_follow_luigis_rule(self):
        for good in ('a.py', 'tests/x/test_a.py'):
            self.assertTrue(luigi_receipt.safe_path(good))
        for bad in ('', '/etc/x', '../x', 'a//b', 'a\\b', 'a/./b'):
            self.assertFalse(luigi_receipt.safe_path(bad))


class Relay(unittest.TestCase):
    ISSUE = {'number': 8, 'user': {'id': ACTIONS}, 'title': 'Shadow gate: latest/v1.0.1/v0.0.4',
             'html_url': 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/8',
             'body': '<!-- shadow-incident:latest/v1.0.1/v0.0.4 -->\nx\n\n```json\n{"patch": "goals-resume-blocked"}\n```\n'}
    PR = {'user': {'id': LUIGI}, 'base': {'repo': {'id': repairs.REPAIRS_ID}},
          'html_url': 'https://github.com/Zeus-Deus/hermes-fork-repairs/pull/3'}

    def comment(self, cid, what, user=LUIGI, issue=8, rocket=0, tail=''):
        return {'id': cid, 'user': {'id': user}, 'issue_url': f'https://api.github.com/repos/x/issues/{issue}',
                'reactions': {'rocket': rocket},
                'body': f'Text\n\nFooter\n<!-- luigi:1481063189#{issue}:{what} -->{tail}'}

    def scan(self, comments, reactions=()):
        def api(path):
            if '/reactions' in path:
                return list(reactions)
            if '/pulls/' in path:
                return self.PR
            if path.endswith('/issues/8'):
                return self.ISSUE
            return {**self.ISSUE, 'user': {'id': OWNER}, 'title': 'Owner issue'}
        with patch.object(luigi_relay, 'api', side_effect=api), patch.object(luigi_relay, 'pages', return_value=iter(comments)):
            return luigi_relay.scan()

    def test_luigis_opened_and_gave_up_comments_become_one_push_each(self):
        events, regate = self.scan([
            self.comment(11, 'opened:3'), self.comment(12, 'escalated:2:budget_exhausted'),
            self.comment(13, 'opened:3', user=777),                        # someone copying the marker
            self.comment(14, 'opened:3', tail='\nmore text'),              # marker not the last line
            self.comment(15, 'opened:3', issue=9),                          # an owner issue, not an incident
            self.comment(16, 'opened:3', rocket=1)],                        # relayed before
            reactions=[{'user': {'id': ACTIONS}}])
        self.assertFalse(regate)
        self.assertEqual([(e['event'], e['comment']) for e in events], [('luigi-pr', '11'), ('luigi-stop', '12')])
        body, key, url = notify.compose(events[0]['event'], events[0])
        self.assertEqual((key, url), ('luigi/11', self.PR['html_url']))
        self.assertIn('Hermes v1.0.1 (goals-resume-blocked)', body)
        body, key, url = notify.compose(events[1]['event'], events[1])
        self.assertEqual((body, key, url), ('Luigi gave up on the fork for Hermes v1.0.1: attempt budget used up',
                                            'luigi/12', self.ISSUE['html_url']))

    def test_a_rocket_from_anyone_else_does_not_count_and_merged_asks_for_the_poll(self):
        events, regate = self.scan([self.comment(16, 'opened:3', rocket=1), self.comment(17, 'merged:3')],
                                   reactions=[{'user': {'id': 777}}])
        self.assertEqual(([e['comment'] for e in events], regate), (['16'], True))
        events, _ = self.scan([self.comment(16, 'opened:3', rocket=1)], reactions=[{'user': {'id': ACTIONS}}])
        self.assertEqual(events, [])

    def test_the_notifier_refuses_foreign_links_and_bad_ids(self):
        good = {'comment': '11', 'base_tag': 'v1.0.1', 'link': self.PR['html_url'], 'patch': 'x'}
        self.assertEqual(notify.compose('luigi-pr', good)[1], 'luigi/11')
        for bad in ({'link': 'https://evil.example/pull/3'}, {'comment': '1x'}, {'base_tag': 'v0.0.4'},
                    {'link': 'https://github.com/Zeus-Deus/hermes-fork-ci/issues/8'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                notify.compose('luigi-pr', {**good, **bad})


class PollAndAlert(unittest.TestCase):
    def test_a_newer_owner_merged_repair_for_this_incident_starts_a_gate(self):
        fix = repairs.Repair(4, 'f' * 40, '2026-12-09T10:00:00Z', 8)
        with patch.object(repairs, 'approved', return_value=[fix]), \
             patch.object(repairs, 'incident_issue', side_effect=lambda n, b, v: (n, b, v) == (8, 'v1.0.1', 'v0.0.4')):
            self.assertEqual(shadow_poll.approved_since('2026-12-09T09:00:00Z', 'v1.0.1', 'v0.0.4'), 4)
            self.assertIsNone(shadow_poll.approved_since('2026-12-09T11:00:00Z', 'v1.0.1', 'v0.0.4'))
            self.assertIsNone(shadow_poll.approved_since('2026-12-09T09:00:00Z', 'v1.0.2', 'v0.0.4'))

    def test_a_red_gate_after_an_approved_repair_alerts_even_if_not_first(self):
        facts = {'base_tag': 'v1.0.1', 'build': 'v0.0.4', 'seed_object': 'c' * 40, 'repairs': '4'}
        run = {'run_attempt': 1, 'run_number': 50, 'display_title': 'Shadow latest pin', 'conclusion': 'failure',
               'actor': {'id': ACTIONS}}
        with tempfile.NamedTemporaryFile('r') as out, patch.dict(os.environ, {'GITHUB_OUTPUT': out.name, 'ALERT': '1'}), \
             patch.object(shadow_report, 'build_base', return_value='v1.0.0'), \
             patch.object(shadow_report, 'first_red', return_value=False):
            shadow_report.alert('repos/x', run, 'latest', facts, ['tests (7)'], [],
                                'https://github.com/Zeus-Deus/hermes-fork-ci/issues/9')
            values = dict(line.split('=', 1) for line in out.read().splitlines())
        event = values.pop('alert')
        body, key, _ = notify.compose(event, values)
        self.assertEqual((body, key), ('Fork for v1.0.1 still fails after the approved repair: tests 7',
                                       'latest/v1.0.1/v0.0.4/red/repair-4'))


if __name__ == '__main__':
    unittest.main()
