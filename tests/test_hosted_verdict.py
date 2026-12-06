"""Exercise the hosted gate offline, including its archive and API boundaries."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from hqlib import hosted_verdict as v
from hqlib.core import EXIT_GATE, Stop


class HostedVerdictTest(unittest.TestCase):
    def setUp(self):
        repo = {'full_name': v.REPO, 'id': v.REPO_ID}
        self.run_metadata = dict(id=v.RUN_ID, run_attempt=1, workflow_id=438631433, path='.github/workflows/shadow.yml',
                        event='workflow_dispatch', head_sha=v.SHADOW_SHA, head_branch='tools', html_url=v.URL,
                        status='completed', conclusion='success', repository=repo, head_repository=repo.copy())
        names = ['prepare', 'verdict', 'incident', *(f'tests ({n})' for n in range(1, 13)),
                 *(f'tests ({n})' for n in ['web', 'ui-tui', 'apps/desktop', 'patch']),
                 *(f'rehearsals ({n})' for n in ['lc-c-cli', 'official-to-fork', 'no-record',
                                                  'fork-then-official,official-base'])]
        self.jobs: list[dict] = [dict(name=name, run_id=v.RUN_ID, run_attempt=1, head_sha=v.SHADOW_SHA, head_branch='tools',
                          status='completed', conclusion='skipped' if name == 'incident' else 'success') for name in names]
        self.verdict = next(job for job in self.jobs if job['name'] == 'verdict')
        self.verdict['steps'] = [dict(name=name, status='completed', conclusion='success') for name in
                                 ('Run python3 -m hqlib.hosted union "$TIP"', 'Require each named job and matrix leg')]
        self.manifest = [f'tests/test_{i}.py' for i in range(1, 13)]
        self.facts = dict(base=v.BASE, tip=v.TIP, base_tag='v0.23.6')
        self.bundle = f'# v2 git bundle\n-{v.BASE} subject\n{v.TIP} refs/heads/candidate\n\nPACK'.encode()
        self.rows = {}
        self.blobs = {}
        self.add('incident-1', {'incident.json': self.facts})
        self.add('candidate-1', {'manifest.json': self.manifest, 'candidate.bundle': self.bundle})
        for i, path in enumerate(self.manifest, 1):
            self.shard(i, files=[path])
        self.get = self.enter_patch(patch.object(v, '_get', side_effect=self.fetch))

    def enter_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def add(self, name, members):
        buf = BytesIO()
        with ZipFile(buf, 'w') as archive:
            for key, value in members.items():
                archive.writestr(key, value if isinstance(value, bytes) else json.dumps(value))
        data = buf.getvalue()
        i = self.rows[name]['id'] if name in self.rows else len(self.rows) + 1
        self.blobs[f'actions/artifacts/{i}/zip'] = data
        self.rows[name] = dict(name=name, id=i, size_in_bytes=len(data), digest='sha256:' + sha256(data).hexdigest(),
                               expired=False, workflow_run=dict(id=v.RUN_ID, head_sha=v.SHADOW_SHA, head_branch='tools',
                                                                repository_id=v.REPO_ID, head_repository_id=v.REPO_ID))

    def shard(self, i, **overrides):
        report = {'slice': i, 'tip': v.TIP, 'files': [self.manifest[i - 1]], **overrides}
        self.add(f'shard-1-{i}', {f'shard-{i}.json': report})

    def fetch(self, path):
        if path == v.ROOT:
            return json.dumps(self.run_metadata).encode()
        if path == v.ROOT + '/attempts/1/jobs?per_page=100':
            return json.dumps(dict(total_count=len(self.jobs), jobs=self.jobs)).encode()
        if path == v.ROOT + '/artifacts?per_page=100':
            return json.dumps(dict(total_count=len(self.rows), artifacts=list(self.rows.values()))).encode()
        return self.blobs[path]

    def verify(self):
        return v.verify_verdict(str(v.RUN_ID), v.TIP, v.BASE)

    def refuses(self):
        with self.assertRaises(Stop) as err:
            self.verify()
        self.assertEqual(err.exception.code, EXIT_GATE)

    def test_exact_run(self):
        result = json.loads(json.dumps(self.verify()))
        self.assertEqual(result['url'], v.URL)
        self.assertEqual(result['python_files'], len(self.manifest))
        self.assertEqual(result['shards'], 12)
        self.assertEqual(len(result['required_jobs']), 22)

    def test_different_requests_rejected_before_fetch(self):
        for args in [(v.RUN_ID + 1, v.TIP, v.BASE), ('0' + str(v.RUN_ID), v.TIP, v.BASE),
                     (v.RUN_ID, v.TIP[:8], v.BASE), (v.RUN_ID, v.TIP, '0' * 40)]:
            with self.subTest(args=args), self.assertRaises(Stop):
                v.verify_verdict(*args)
        self.get.assert_not_called()

    def test_controller_repository_dispatch_and_attempt(self):
        for key, wrong in [('run_attempt', 2), ('id', 3), ('head_sha', '1' * 40), ('head_branch', 'main'),
                           ('path', '.github/workflows/rehearsal.yml'), ('workflow_id', 4), ('event', 'push'),
                           ('conclusion', 'failure'), ('status', 'in_progress'), ('html_url', 'elsewhere'),
                           ('repository', {'id': v.REPO_ID, 'full_name': 'another/repo'}),
                           ('head_repository', {'id': 42, 'full_name': v.REPO})]:
            with self.subTest(key=key), patch.dict(self.run_metadata, {key: wrong}):
                self.refuses()

    def test_required_jobs_and_attempt(self):
        job = self.jobs.pop()
        self.refuses()
        self.jobs.extend([job, job.copy()])
        self.refuses()
        self.jobs.pop()
        for fields in [dict(status='queued'), dict(conclusion='skipped'), dict(run_attempt=2), dict(run_id=123)]:
            with self.subTest(fields=fields), patch.dict(job, fields):
                self.refuses()

    def test_verdict_job_cannot_skip_union(self):
        self.verdict['steps'][0]['conclusion'] = 'skipped'
        self.refuses()

    def test_refuses_partial_jobs_page(self):
        self.get.side_effect = lambda path: (json.dumps(dict(total_count=len(self.jobs) + 1, jobs=self.jobs))
                                             if '/jobs?' in path else self.fetch(path))
        self.refuses()

    def test_stale_tampered_expired_missing_artifacts(self):
        row = self.rows['shard-1-2']
        for change in [dict(expired=True), dict(digest='sha256:' + '0' * 64), dict(name='shard-2-2'),
                       dict(workflow_run={**row['workflow_run'], 'id': 42})]:
            with self.subTest(change=change), patch.dict(row, change):
                self.refuses()
        del self.rows['shard-1-2']
        self.refuses()

    def test_both_prepared_facts_and_bundle_must_match(self):
        for key in ['tip', 'base', 'base_tag']:
            self.add('incident-1', {'incident.json': {**self.facts, key: 'wrong'}})
            self.refuses()
        self.add('incident-1', {'incident.json': self.facts})
        for sha in [v.BASE, v.TIP]:
            self.add('candidate-1', {'manifest.json': self.manifest,
                                     'candidate.bundle': self.bundle.replace(sha.encode(), b'0' * 40)})
            self.refuses()

    def test_shard_union_must_be_complete_and_disjoint(self):
        for changes in [dict(slice=2), dict(tip=v.BASE), dict(files=[]), dict(files=self.manifest[:2]),
                        dict(files=[self.manifest[1]]), dict(files=['other.py'])]:
            with self.subTest(changes=changes):
                self.shard(1, **changes)
                self.refuses()
        self.shard(1)
        self.add('candidate-1', {'manifest.json': self.manifest + self.manifest[:1], 'candidate.bundle': self.bundle})
        self.refuses()

    def test_bad_evidence_raises_project_stop(self):
        self.add('incident-1', {'incident.json': b'not-json'})
        self.refuses()
        self.add('incident-1', {'unexpected.json': self.facts})
        self.refuses()
        data = b'not a zip'
        self.blobs['actions/artifacts/1/zip'] = data
        self.rows['incident-1'].update(size_in_bytes=len(data), digest='sha256:' + sha256(data).hexdigest())
        self.refuses()

    def test_rejects_rerun_started_during_verification(self):
        run = deepcopy(self.run_metadata)
        def fetch(path):
            if path == v.ROOT:
                value = json.dumps(run)
                run['run_attempt'] = 2
                return value
            return self.fetch(path)
        self.get.side_effect = fetch
        self.refuses()
