"""The publish gate accepts only its own successful, complete live rehearsal."""
import unittest
from unittest.mock import patch

from hqlib import hosted_rehearsal as live
from hqlib.core import Stop


class LiveTest(unittest.TestCase):
    def setUp(self):
        self.state = {'tag': 'v0.0.3', 'tip': 'a' * 40}
        self.receipt = {'id': 42, 'request': 'b' * 32, 'url': f'https://github.com/{live.REPO}/actions/runs/42'}
        self.data = {'workflow_id': 439390900, 'path': '.github/workflows/live-rehearsal.yml',
                     'head_sha': live.SHA, 'event': 'workflow_dispatch', 'head_branch': 'tools',
                     'id': 42, 'run_attempt': 1, 'display_title': f"live published v0.0.3 {'a'*40} {'b'*32}",
                     'html_url': self.receipt['url'], 'repository': {'full_name': live.REPO},
                     'head_repository': {'full_name': live.REPO}, 'status': 'completed', 'conclusion': 'success'}
        self.jobs = [{'name': f'live published / {leg}', 'status': 'completed', 'conclusion': 'success',
                      'head_sha': live.SHA, 'run_id': 42, 'run_attempt': 1} for leg in live.LEGS['published']]

    def verify(self, **overrides):
        with patch.object(live, 'api', side_effect=[dict(self.data, **overrides), {'total_count': 3, 'jobs': self.jobs}]):
            live.wait(self.state, 'published', self.receipt)

    def test_exact_run(self):
        self.verify()

    def test_dispatch_visible_after_transient_not_found(self):
        replies = [Stop('HTTP 404'), dict(self.data, status='queued', display_title=''), self.data,
                   {'total_count': 3, 'jobs': self.jobs}]
        with patch.object(live, 'api', side_effect=replies), patch.object(live.time, 'sleep') as sleep:
            live.wait(self.state, 'published', self.receipt)
        self.assertEqual([args for args, _ in sleep.call_args_list], [(3,), (3,)])

    def test_wrong_request_controller_attempt_or_result(self):
        for field, value in [('head_sha', '0'*40), ('run_attempt', 2), ('display_title', 'another request'),
                             ('conclusion', 'failure'), ('head_repository', {'full_name': 'another/repo'})]:
            with self.subTest(field), self.assertRaises(Stop):
                self.verify(**{field: value})

    def test_skipped_or_missing_leg(self):
        self.jobs[0]['conclusion'] = 'skipped'
        with self.assertRaises(Stop):
            self.verify()
        self.jobs.pop(0)
        with self.assertRaises(Stop):
            self.verify()
