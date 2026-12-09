"""The automatic publisher: which gate run it accepts, when it stays out, and that it never takes a
second build number for a commit an interrupted run already tagged."""
import contextlib
from hashlib import sha256
import io
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, PropertyMock, patch
from zipfile import ZipFile

from hqlib import autopublish, hosted_rehearsal, publish
from hqlib import hosted_verdict as v
from hqlib.core import Config, Stop, queue_git

try:
    from test_hq import Lab, sh
except ImportError:   # run as tests.test_autopublish
    from tests.test_hq import Lab, sh

CONTROLLER, RUN = 'c' * 40, 555
TIP, BASE, OBJ, SEED = 'a' * 40, 'b' * 40, 'd' * 40, 'e' * 40
TITLE = f'Shadow latest v0.23.7/{OBJ}/v0.0.3/{SEED}'


class Gate:
    """A green automatic gate run as the API reports it."""

    def __init__(self):
        repo = {'full_name': v.REPO, 'id': v.REPO_ID}
        self.run = dict(id=RUN, run_attempt=1, workflow_id=v.WORKFLOW_ID, path='.github/workflows/shadow.yml',
                        event='workflow_dispatch', head_sha=CONTROLLER, head_branch='tools', status='completed',
                        html_url=f'https://github.com/{v.REPO}/actions/runs/{RUN}', conclusion='success',
                        repository=repo, head_repository=dict(repo), display_title=TITLE,
                        actor={'id': 41898282}, triggering_actor={'id': 41898282})
        idle = ('incident', 'alert', 'receipt', 'handoff-alert')
        names = [*v.REQUIRED, 'handoff', *idle]
        self.jobs = [dict(name=n, run_id=RUN, run_attempt=1, head_sha=CONTROLLER, head_branch='tools', status='completed',
                          conclusion='skipped' if n in idle else 'success') for n in names]
        next(j for j in self.jobs if j['name'] == 'verdict')['steps'] = [
            dict(name=n, status='completed', conclusion='success')
            for n in ('Run python3 -m hqlib.hosted union "$TIP"', 'Require each named job and matrix leg')]
        self.manifest = [f'tests/test_{i}.py' for i in range(1, 13)]
        self.facts = dict(base=BASE, tip=TIP, base_tag='v0.23.7', base_object=OBJ, build='v0.0.3', seed_object=SEED)
        self.bundle = f'# v2 git bundle\n-{BASE} subject\n{TIP} refs/heads/candidate\n\nPACK'.encode()
        self.rows, self.blobs = {}, {}
        self.pack()

    def pack(self):
        self.add('incident-1', {'incident.json': self.facts})
        self.add('candidate-1', {'manifest.json': self.manifest, 'candidate.bundle': self.bundle})
        for i, path in enumerate(self.manifest, 1):
            self.add(f'shard-1-{i}', {f'shard-{i}.json': {'slice': i, 'tip': self.facts['tip'], 'files': [path]}})

    def add(self, name, members):
        buf = BytesIO()
        with ZipFile(buf, 'w') as archive:
            for key, value in members.items():
                archive.writestr(key, value if isinstance(value, bytes) else json.dumps(value))
        data = buf.getvalue()
        i = self.rows[name]['id'] if name in self.rows else len(self.rows) + 1
        self.blobs[f'actions/artifacts/{i}/zip'] = data
        self.rows[name] = dict(name=name, id=i, size_in_bytes=len(data), digest='sha256:' + sha256(data).hexdigest(),
                               expired=False, workflow_run=dict(id=RUN, head_sha=CONTROLLER, head_branch='tools',
                                                                repository_id=v.REPO_ID, head_repository_id=v.REPO_ID))

    def fetch(self, path):
        root = f'actions/runs/{RUN}'
        if path == root:
            return json.dumps(self.run).encode()
        if path == root + '/attempts/1/jobs?per_page=100':
            return json.dumps(dict(total_count=len(self.jobs), jobs=self.jobs)).encode()
        if path == root + '/artifacts?per_page=100':
            return json.dumps(dict(total_count=len(self.rows), artifacts=list(self.rows.values()))).encode()
        return self.blobs[path]


class AutomaticVerdictTest(unittest.TestCase):
    def setUp(self):
        self.gate = Gate()
        p = patch.object(v, '_get', side_effect=lambda path: self.gate.fetch(path))
        p.start()
        self.addCleanup(p.stop)

    def test_a_first_attempt_at_the_publishers_revision_names_its_own_candidate(self):
        verdict, bundle = v.candidate(RUN, CONTROLLER)
        self.assertEqual(bundle, self.gate.bundle)
        self.assertEqual({k: verdict[k] for k in ('run_id', 'workflow_sha', 'tip', 'base_sha', 'base_tag', 'build',
                                                  'base_object', 'seed_object', 'python_files')},
                         dict(run_id=RUN, workflow_sha=CONTROLLER, tip=TIP, base_sha=BASE, base_tag='v0.23.7', build='v0.0.3',
                              base_object=OBJ, seed_object=SEED, python_files=12))
        self.assertEqual(v.verify_verdict(str(RUN), TIP, BASE, CONTROLLER), json.loads(json.dumps(verdict)))

    def test_the_caller_cannot_publish_another_commit_or_borrow_the_manual_pin(self):
        for args in [(RUN, BASE, BASE, CONTROLLER), (RUN, TIP, TIP, CONTROLLER), (RUN, TIP, BASE, 'f' * 40),
                     (RUN, TIP, BASE, None), (RUN, TIP, BASE, 'tools'), ('1x', TIP, BASE, CONTROLLER)]:
            with self.subTest(args=args), self.assertRaises(Stop):
                v.verify_verdict(*args)
        with self.assertRaises(Stop):
            v.candidate(RUN, None)

    def test_run_identity(self):
        for key, wrong in [('head_sha', 'f' * 40), ('run_attempt', 2), ('conclusion', 'failure'), ('event', 'push'),
                           ('actor', {'id': 7}), ('triggering_actor', {'id': 7}), ('display_title', 'Shadow fixture cold'),
                           ('display_title', TITLE + '/x'), ('display_title', TITLE.replace('v0.23.7', 'v0.0.9')),
                           ('head_branch', 'other'), ('workflow_id', 1)]:
            with self.subTest(key=key, wrong=wrong), patch.dict(self.gate.run, {key: wrong}), self.assertRaises(Stop):
                v.candidate(RUN, CONTROLLER)

    def test_prepared_facts_must_be_what_was_dispatched_and_well_formed(self):
        for change in [dict(build='v0.0.2'), dict(seed_object='f' * 40), dict(base_object='f' * 40), dict(base_tag='v0.23.6'),
                       dict(tip='short'), dict(tip=BASE), dict(base=None)]:
            gate = self.gate = Gate()
            gate.facts.update(change)
            gate.pack()
            with self.subTest(change=change), self.assertRaises(Stop):
                v.candidate(RUN, CONTROLLER)

    def test_missing_job_or_shard_refuses(self):
        self.gate.jobs.pop()
        with self.assertRaises(Stop):
            v.candidate(RUN, CONTROLLER)
        self.gate = Gate()
        next(j for j in self.gate.jobs if j['name'] == 'alert')['conclusion'] = 'success'   # a gate that alerted was red
        with self.assertRaises(Stop):
            v.candidate(RUN, CONTROLLER)
        self.gate = Gate()
        del self.gate.rows['shard-1-4']
        with self.assertRaises(Stop):
            v.candidate(RUN, CONTROLLER)

    def test_the_gate_must_have_handed_itself_over_and_had_nothing_to_report(self):
        for name, result in [('handoff', 'skipped'), ('handoff', 'failure'), ('handoff-alert', 'success')]:
            self.gate = Gate()
            next(j for j in self.gate.jobs if j['name'] == name)['conclusion'] = result
            with self.subTest(name=name, result=result), self.assertRaises(Stop):
                v.candidate(RUN, CONTROLLER)
        self.gate = Gate()
        self.gate.jobs = [j for j in self.gate.jobs if j['name'] != 'handoff']   # a gate from before the handoff
        with self.assertRaises(Stop):
            v.candidate(RUN, CONTROLLER)


class FakeGitHub:
    """Releases of the distribution, as publish.gh and `gh release create` see them."""

    def __init__(self, dist):
        self.dist, self.releases, self.latest, self.calls = dist, {}, '', []

    def gh(self, *args, check=True):
        args = list(args)
        self.calls.append(args)
        jq = args[args.index('--jq') + 1] if '--jq' in args else None
        if args[0] == 'api':
            path = args[1]
            if path.endswith('/releases/latest'):
                return self.latest
            if found := re.search(r'/releases/tags/(.+)$', path):
                release = self.releases.get(found[1])
                if release is None:
                    return ''
                if jq:
                    return {'.tag_name': found[1], '.prerelease': 'true' if release['prerelease'] else 'false'}[jq]
                return json.dumps({'draft': False, **release})
            if found := re.search(r'/git/ref/tags/(.+)$', path):
                return sh(self.dist, 'git', 'rev-parse', 'refs/tags/' + found[1])
            if found := re.search(r'/commits/(.+)$', path):
                return sh(self.dist, 'git', 'rev-parse', found[1] + '^{commit}')
        if args[:2] == ['release', 'edit']:
            if '--prerelease=false' in args:
                self.releases[args[2]]['prerelease'] = False
            if '--latest' in args:
                self.latest = args[2]
            return ''
        raise AssertionError(args)

    def run(self, args, **kwargs):
        assert args[:3] == ['gh', 'release', 'create'] and '--prerelease' in args, args
        self.releases[args[3]] = {'prerelease': True, 'title': args[args.index('--title') + 1], 'body': kwargs['stdin']}
        return Mock(returncode=0, stdout='')


class AutomaticReleaseTest(Lab):
    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.dist = root / 'dist.git'
        sh(root, 'git', 'init', '-q', '--bare', str(self.dist))
        self.cfg.dist, self.cfg.upstream = 'Zeus-Deus/hermes-fork', 'NousResearch/hermes-agent'
        self.github = FakeGitHub(self.dist)
        (root / 'out').mkdir()
        for p in (patch.object(Config, 'dist_url', new_callable=PropertyMock, return_value=str(self.dist)),
                  patch.object(publish, 'gh', side_effect=self.github.gh), patch.object(publish, 'run', side_effect=self.github.run),
                  patch.object(publish, 'ROOT', root / 'out'), patch.object(publish, 'landing_readme', return_value='readme\n'),
                  patch.object(publish, 'actions_off', Mock(return_value=True)),
                  patch.object(hosted_rehearsal, 'controller'), contextlib.redirect_stdout(io.StringIO())):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)
        self.preflight = patch.object(publish, 'preflight').start()
        self.addCleanup(patch.stopall)
        # v0.0.1 on v0.1.0 is out; official v0.2.0 appears and the gate replays the queue onto it.
        git = self.start()
        self.add(self.port('a', {'a.txt': 'a\n', 'tests/test_a.py': 'x = 1\n'}), name='a')
        old = git('rev-parse', 'HEAD')
        self.clone('tag', '-a', 'v0.0.1', old, '-m', f"Hermes 0.1.0-fork.1 (1 patches)\n\nBase: v0.1.0 {git('rev-parse', 'v0.1.0^{commit}')}")
        self.clone('push', '-q', str(self.dist), 'refs/tags/v0.1.0', 'refs/tags/v0.0.1')
        self.github.releases['v0.0.1'], self.github.latest = {'prerelease': False}, 'v0.0.1'
        self.write(self.up, 'new.txt', 'upstream\n')
        self.commit(self.up, 'release 2')
        sh(self.up, 'git', 'tag', '-a', 'v0.2.0', '-m', 'v0.2.0')
        from hqlib import ops
        ops.sync(self.cfg, None, abort=False)
        self.git = queue_git(self.cfg)
        self.tip = self.git('rev-parse', 'HEAD')
        self.verdict = dict(run_id=77, url='https://github.com/x/actions/runs/77', run_attempt=1, shards=12, python_files=10,
                            tip=self.tip, base_tag='v0.2.0', build='v0.0.1',
                            seed_object=sh(self.dist, 'git', 'rev-parse', 'refs/tags/v0.0.1'),
                            base_object=self.clone('rev-parse', 'refs/tags/v0.2.0'))
        self.verify = patch.object(publish.hosted_verdict, 'verify_verdict', side_effect=lambda *a: dict(self.verdict)).start()
        self.dispatch = patch.object(hosted_rehearsal, 'dispatch', side_effect=lambda state, kind, sha: {'id': kind}).start()
        self.wait = patch.object(hosted_rehearsal, 'wait').start()

    def release(self):
        return publish.release(self.cfg, self.git, ci_run='77', controller=CONTROLLER)

    def tags(self):
        return sorted(sh(self.dist, 'git', 'tag', '--list', 'v0.0.*').split())

    def new_runner(self):
        publish.state_file(self.cfg).unlink()
        self.clone('tag', '-d', 'v0.0.2')

    def test_publishes_the_next_build_like_a_manual_release(self):
        state = self.release()
        self.assertEqual((state['tag'], state['title'], state['previous']), ('v0.0.2', 'Hermes 0.2.0-fork.1 (1 patches)', 'v0.0.1'))
        self.assertEqual((self.tags(), self.github.latest), (['v0.0.1', 'v0.0.2'], 'v0.0.2'))
        self.assertEqual(sh(self.dist, 'git', 'rev-parse', 'v0.0.2^{commit}'), self.tip)
        self.assertEqual(sh(self.dist, 'git', 'rev-parse', 'refs/tags/v0.2.0'), self.verdict['base_object'])
        release = self.github.releases['v0.0.2']
        self.assertEqual((release['prerelease'], release['title']), (False, state['title']))
        self.assertIn('Official Hermes Agent v0.2.0', release['body'])
        self.assertIn('Hosted release gate: https://github.com/x/actions/runs/77', release['body'])
        self.assertTrue(all(call.args[3:] == (CONTROLLER,) for call in self.verify.call_args_list))
        self.assertEqual([call.args[1:] for call in self.dispatch.call_args_list], [('candidate', CONTROLLER), ('published', CONTROLLER)])
        self.assertTrue(all(call.args[3] == CONTROLLER for call in self.wait.call_args_list))
        self.assertGreaterEqual(self.preflight.call_count, 2)
        self.assertFalse(publish.state_file(self.cfg).exists())
        self.assertTrue((Path(self.tmp.name) / 'out' / 'PATCHES.md').read_text().startswith('# Patches in v0.0.2'))

    def test_a_new_runner_continues_the_same_number_at_every_stage(self):
        # the push arrived, the release was never created
        with patch.object(publish, 'run', side_effect=Stop('network')), self.assertRaisesRegex(Stop, 'network'):
            self.release()
        self.assertEqual((self.tags(), self.github.latest, 'v0.0.2' in self.github.releases), (['v0.0.1', 'v0.0.2'], 'v0.0.1', False))
        self.new_runner()
        # now the candidate drill is red: the prerelease stays invisible
        self.wait.side_effect = Stop('red drill')
        with self.assertRaisesRegex(Stop, 'red drill'):
            self.release()
        self.assertEqual((self.github.releases['v0.0.2']['prerelease'], self.github.latest), (True, 'v0.0.1'))
        self.new_runner()
        self.wait.side_effect = None
        state = self.release()
        self.assertEqual((state['tag'], self.tags(), self.github.latest), ('v0.0.2', ['v0.0.1', 'v0.0.2'], 'v0.0.2'))
        self.assertEqual(self.github.releases['v0.0.2']['title'], 'Hermes 0.2.0-fork.1 (1 patches)')

    def test_a_red_update_drill_takes_the_release_back_and_leaves_it_to_the_owner(self):
        self.wait.side_effect = lambda state, kind, receipt, sha: (_ for _ in ()).throw(Stop('red update')) if kind == 'published' else None
        with self.assertRaisesRegex(Stop, 'v0.0.1 is the latest release again'):
            self.release()
        self.assertEqual((self.github.latest, self.github.releases['v0.0.2']['prerelease']), ('v0.0.1', False))
        self.assertIs(json.loads(publish.state_file(self.cfg).read_text())['withdrawn'], True)
        self.assertIn('update drill failed after publishing v0.0.2, v0.0.1 is latest again', autopublish.why(self.cfg, Stop('x')))
        self.new_runner()
        self.wait.side_effect = None
        with self.assertRaisesRegex(Stop, 'needs the owner'):
            self.release()
        self.assertEqual((self.tags(), self.github.latest), (['v0.0.1', 'v0.0.2'], 'v0.0.1'))

    def test_refuses_when_the_gate_no_longer_describes_the_next_build(self):
        cases = [dict(seed_object='0' * 40), dict(base_object='0' * 40), dict(build='v0.0.9')]
        for change in cases:
            with self.subTest(change=change), patch.dict(self.verdict, change), self.assertRaises(Stop):
                self.release()
        self.github.latest = 'v0.0.0'
        with self.assertRaises(Stop):
            self.release()
        self.github.latest = 'v0.0.1'
        with self.assertRaisesRegex(Stop, 'needs the gate run'):
            publish.release(self.cfg, self.git, controller=CONTROLLER)
        self.assertEqual(self.tags(), ['v0.0.1'])

    def test_a_build_already_on_this_official_release_is_not_published_again(self):
        self.release()
        self.clone('tag', '-d', 'v0.0.2')   # a new runner
        # A gate that replayed v0.0.2 onto the same official release yields the same commit.
        self.verdict.update(build='v0.0.2', seed_object=sh(self.dist, 'git', 'rev-parse', 'refs/tags/v0.0.2'))
        with self.assertRaises(Stop):
            self.release()
        self.assertEqual((self.tags(), self.github.latest), (['v0.0.1', 'v0.0.2'], 'v0.0.2'))

    def test_an_unreachable_distribution_is_not_an_empty_one(self):
        with patch.object(Config, 'dist_url', new_callable=PropertyMock, return_value=str(self.dist) + '-missing'), \
             self.assertRaises(Stop):
            self.release()


class DecideTest(unittest.TestCase):
    def setUp(self):
        autopublish.named.clear()
        self.addCleanup(autopublish.named.clear)

    def decide(self, *, run=None, configured=True, tools=CONTROLLER, official='v0.23.7', latest='v0.0.3', fork_base='v0.23.6',
               latest_commit=TIP, official_object=OBJ, publishes=(), states=('completed',)):
        row = {'path': '.github/workflows/shadow.yml', 'conclusion': 'success', 'display_title': TITLE, 'head_sha': CONTROLLER,
               **(run or {})}
        states = list(states)
        self.polls = 0

        def api(path):
            if '/workflows/publish.yml/runs?' in path:
                self.assertIn('status=success', path)
                return {'workflow_runs': list(publishes)}
            if '/actions/runs/' in path:
                self.polls += 1
                return {**row, 'status': states.pop(0) if len(states) > 1 else states[0]}
            if path.endswith('/git/ref/heads/tools'):
                return {'object': {'sha': tools}}
            return {'sha': latest_commit}
        verdict = dict(base_tag='v0.23.7', build='v0.0.3', base_object=OBJ, seed_object=SEED, tip=TIP, base_sha=BASE)
        cfg = Mock(dist=autopublish.DIST, upstream=autopublish.UPSTREAM)
        with tempfile.NamedTemporaryFile('r') as out, patch.dict(os.environ, {'GITHUB_OUTPUT': out.name, 'GITHUB_RUN_ID': '900'}), \
             patch.object(autopublish.time, 'sleep'), \
             patch.object(autopublish, 'api', side_effect=api), \
             patch.object(autopublish, 'stable', side_effect=lambda repo, *_: official if repo == autopublish.UPSTREAM else latest), \
             patch.object(autopublish, 'tag_pin', side_effect=lambda repo, tag: official_object if repo == autopublish.UPSTREAM else SEED), \
             patch.object(autopublish, 'build_base', return_value=fork_base), \
             patch.object(autopublish.hosted_verdict, 'candidate', return_value=(verdict, b'bundle')) as candidate:
            try:
                return autopublish.decide(cfg, RUN, CONTROLLER, configured), candidate, out.read()
            finally:
                self.facts = out.read() or getattr(self, 'facts', '')

    def test_a_current_green_gate_for_a_new_official_release_is_published(self):
        (verdict, bundle), candidate, facts = self.decide()
        self.assertEqual((verdict['tip'], bundle), (TIP, b'bundle'))
        candidate.assert_called_once_with(RUN, CONTROLLER)

    def test_an_interrupted_promotion_is_continued(self):
        (verdict, _), _, _ = self.decide(latest='v0.0.4', latest_commit=TIP)
        self.assertEqual(verdict['build'], 'v0.0.3')

    def test_reasons_to_stay_out_are_not_failures(self):
        for case, text in [(dict(configured=False), 'not configured'), (dict(run={'display_title': 'Shadow fixture cold'}), 'tested a fixture'),
                           (dict(run={'conclusion': 'failure'}), 'not a green gate'), (dict(run={'head_sha': 'f' * 40}), 'controller changed'),
                           (dict(tools='f' * 40), 'controller changed'), (dict(official='v0.23.8'), 'now v0.23.8'),
                           (dict(fork_base='v0.23.7'), 'already built on v0.23.7'), (dict(fork_base='v0.24.0'), 'already built'),
                           (dict(latest='v0.0.4', latest_commit='9' * 40), 'v0.0.4 was published')]:
            with self.subTest(case=case), self.assertRaisesRegex(autopublish.Skip, text):
                self.decide(**case)

    def test_reasons_to_stay_out_reach_the_owner_except_a_repeat_or_a_red_gate(self):
        for case in [dict(configured=False), dict(official='v0.23.8'), dict(fork_base='v0.23.7'), dict(tools='f' * 40),
                     dict(run={'display_title': 'Shadow fixture warm'})]:
            with self.subTest(case=case), self.assertRaises(autopublish.Skip) as skip:
                self.decide(**case)
            self.assertFalse(skip.exception.quiet)
        for run in [{'conclusion': 'failure'}, {'conclusion': 'failure', 'display_title': 'Shadow broken '}]:
            with self.subTest(run=run), self.assertRaisesRegex(autopublish.Skip, 'not a green gate') as skip:
                self.decide(run=run)
            self.assertTrue(skip.exception.quiet)

    def test_a_repeated_trigger_for_a_handled_gate_is_a_no_op(self):
        earlier = [{'id': 801, 'conclusion': 'success', 'display_title': f'Publish after gate {RUN}'}]
        with patch.object(autopublish.hosted_verdict, 'candidate', side_effect=AssertionError), \
             self.assertRaisesRegex(autopublish.Skip, 'publish run 801 already handled gate 555') as skip:
            self.decide(publishes=earlier)
        self.assertTrue(skip.exception.quiet)
        self.assertIn('base_tag=v0.23.7', self.facts)
        for row in [{'id': 802, 'conclusion': 'success', 'display_title': f'Publish after gate {RUN} (repeat)'}]:
            with self.subTest(row=row), self.assertRaises(autopublish.Skip):
                self.decide(publishes=[row])
        # Not this gate, this very run, or an earlier attempt that did not finish: publish.
        for row in [{'id': 803, 'conclusion': 'success', 'display_title': f'Publish after gate {RUN}5'},
                    {'id': 804, 'conclusion': 'success', 'display_title': f'Publish after gate 1{RUN}'},
                    {'id': 900, 'conclusion': 'success', 'display_title': f'Publish after gate {RUN}'},
                    {'id': 805, 'conclusion': 'failure', 'display_title': f'Publish after gate {RUN}'}]:
            with self.subTest(row=row):
                (verdict, _), _, _ = self.decide(publishes=[row])
                self.assertEqual(verdict['tip'], TIP)

    def test_waits_for_the_gate_that_handed_itself_over_to_finish(self):
        (verdict, _), _, _ = self.decide(states=('in_progress', 'in_progress', 'completed'))
        self.assertEqual((verdict['tip'], self.polls), (TIP, 3))
        autopublish.named.clear()
        with patch.object(autopublish, 'GATE_WAIT', -1), self.assertRaisesRegex(Stop, 'did not finish'):
            self.decide(states=('in_progress',))
        self.assertEqual(autopublish.named, {})

    def test_without_an_app_no_evidence_is_fetched_and_a_moved_official_tag_is_a_failure(self):
        with patch.object(autopublish.hosted_verdict, 'candidate', side_effect=AssertionError), self.assertRaises(autopublish.Skip):
            self.decide(configured=False)
        with self.assertRaisesRegex(Stop, 'not the object the gate tested'):
            self.decide(official_object='0' * 40)


class MainTest(unittest.TestCase):
    """What the notify job is told: every outcome of a handed-over gate, except a repeat."""

    def main(self, outcome):
        env = {'GITHUB_REPOSITORY': v.REPO, 'GITHUB_REF': 'refs/heads/tools', 'SOURCE_RUN': str(RUN), 'GITHUB_SHA': CONTROLLER,
               'GITHUB_SERVER_URL': 'https://github.com', 'GITHUB_RUN_ID': '900', 'PUBLISHER_APP_ID': '1',
               'PUBLISHER_APP_PRIVATE_KEY': 'k'}
        cfg = Mock(dist=autopublish.DIST, upstream=autopublish.UPSTREAM, work=Path('/nonexistent'))
        autopublish.named.clear()
        self.addCleanup(autopublish.named.clear)
        with tempfile.NamedTemporaryFile('r') as out, patch.dict(os.environ, {**env, 'GITHUB_OUTPUT': out.name}), \
             patch.object(autopublish, 'load_config', return_value=cfg), patch.object(autopublish, 'decide', side_effect=outcome), \
             patch.object(autopublish, 'why', side_effect=lambda cfg, stop: 'publisher ' + str(stop)), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                autopublish.main()
            except SystemExit:
                pass
            return dict(line.split('=', 1) for line in out.read().splitlines())

    def test_a_skip_is_reported_once_with_a_plain_reason(self):
        def skip(*_):
            autopublish.named.update(base_tag='v1.0.0', build='v0.0.4')
            raise autopublish.Skip('the controller changed since this gate ran; the poll tests again')
        self.assertEqual(self.main(skip), dict(
            outcome='skipped', notify='not-published', reason='the controller changed since this gate ran the poll tests again',
            link=f'https://github.com/{v.REPO}/actions/runs/900'))

    def test_a_repeat_stays_quiet(self):
        def repeat(*_):
            raise autopublish.Skip('publish run 801 already handled gate 555', quiet=True)
        self.assertEqual(self.main(repeat), dict(outcome='skipped'))

    def test_a_failure_before_the_gate_was_read_still_reports(self):
        def stuck(*_):
            raise Stop('gate run 555 did not finish within 30 minutes', 2)
        self.assertEqual(self.main(stuck)['notify'], 'not-published')

        def late(*_):
            autopublish.named.update(base_tag='v1.0.0', build='v0.0.4')
            raise Stop('hosted verdict: wrong run run_attempt', 2)
        self.assertEqual(self.main(late)['notify'], 'publish-failed')


class WorkflowTest(unittest.TestCase):
    """The handoff as wired in the workflows (plain text: the runner's Python has no YAML module)."""

    def read(self, name):
        return (Path(__file__).resolve().parents[1] / '.github' / 'workflows' / name).read_text()

    def test_the_gate_hands_over_its_own_run_and_alerts_when_it_cannot(self):
        gate = self.read('shadow.yml')
        handoff = gate.split('\n  handoff:\n')[1].split('\n  handoff-alert:\n')[0]
        self.assertIn("if: needs.verdict.result == 'success' && github.ref == 'refs/heads/tools'", handoff)
        self.assertIn('permissions: {contents: read, actions: write}', handoff)
        self.assertIn('gh workflow run publish.yml --repo "$GITHUB_REPOSITORY" --ref tools -f run="$GITHUB_RUN_ID"', handoff)
        self.assertNotIn('secrets.', handoff)
        alert = gate.split('\n  handoff-alert:\n')[1].split('\n  incident:\n')[0]
        self.assertIn("needs.handoff.result != 'success'", alert)
        self.assertIn('EVENT: not-published', alert)
        self.assertIn('environment: notify', alert)

    def test_the_publisher_is_started_by_the_gate_and_holds_the_lock(self):
        flow = self.read('publish.yml')
        self.assertIn('\non:\n  workflow_dispatch:\n', flow)
        self.assertNotIn('workflow_run:', flow)
        self.assertIn("github.actor_id == '41898282' && inputs.run != ''", flow)
        self.assertIn("group: ${{ inputs.run && 'publish-distribution' ||", flow)
        self.assertIn('cancel-in-progress: false', flow)
        self.assertIn("inputs.run != '' && (needs.publish.result == 'failure' || needs.publish.result == 'cancelled')", flow)
        self.assertIn('GATE: ${{ inputs.run }}', flow)
        # Titles the duplicate check reads.
        self.assertIn("format('Publish after gate {0}{1}', inputs.run, github.actor_id != '41898282' && ' (repeat)' || '')", flow)


class PublisherTest(unittest.TestCase):
    KEY = '-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----\n'

    def publisher(self, app=None, installs=None, repos=None, token=None):
        calls = []
        answers = {('GET', '/app'): app or {'permissions': dict(autopublish.PERMISSIONS)},
                   ('GET', '/app/installations?per_page=100'): installs if installs is not None else [
                       {'id': 9, 'account': {'login': 'Zeus-Deus'}, 'repository_selection': 'selected', 'suspended_at': None}],
                   ('GET', '/installation/repositories?per_page=100'): repos or {'total_count': 1, 'repositories': [{'id': autopublish.DIST_ID}]},
                   ('DELETE', '/installation/token'): None}

        def call(method, path, bearer, body=None):
            calls.append((method, path, body))
            if method == 'POST':
                if body == {'permissions': {'metadata': 'read'}}:
                    return {'token': 'probe'}
                return token or {'token': 'tok', 'permissions': dict(autopublish.PERMISSIONS), 'repository_selection': 'selected',
                                 'repositories': [{'id': autopublish.DIST_ID}]}
            return answers[(method, path)]
        p = autopublish.Publisher('123', self.KEY)
        p._jwt, p._call = lambda: 'jwt', call
        return p, calls

    def test_exactly_the_three_permissions_on_exactly_the_distribution(self):
        p, calls = self.publisher()
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.dict(os.environ, {}, clear=False):
            p.check()
            self.assertEqual(p.fresh(), 'tok')
            self.assertEqual(p.fresh(), 'tok')
            self.assertEqual(os.environ['GIT_CONFIG_KEY_0'], 'url.https://github.com/Zeus-Deus/hermes-fork.git.insteadOf')
            self.assertEqual(os.environ['GIT_CONFIG_VALUE_0'], 'git@github.com:Zeus-Deus/hermes-fork.git')
            self.assertTrue(os.environ['GIT_CONFIG_KEY_1'].startswith('http.https://github.com/Zeus-Deus/hermes-fork.git.'))
        mint = [c for c in calls if c[0] == 'POST' and c[2] != {'permissions': {'metadata': 'read'}}]
        self.assertEqual(mint, [('POST', '/app/installations/9/access_tokens',
                                 {'repository_ids': [autopublish.DIST_ID], 'permissions': autopublish.PERMISSIONS})])
        self.assertIn(('DELETE', '/installation/token', None), calls)
        self.assertEqual(sorted(line for line in out.getvalue().split() if line.startswith('::add-mask::'))[0][:12], '::add-mask::')
        self.assertEqual(out.getvalue().count('::add-mask::'), 3)

    def test_a_broader_app_is_refused_before_any_token_for_the_distribution(self):
        more = {'permissions': {**autopublish.PERMISSIONS, 'administration': 'write'}}
        less = {'permissions': {'contents': 'write', 'metadata': 'read'}}
        one = {'id': 9, 'account': {'login': 'Zeus-Deus'}, 'repository_selection': 'selected'}
        for kwargs in [dict(app=more), dict(app=less), dict(installs=[]), dict(installs=[one, one]),
                       dict(installs=[{**one, 'repository_selection': 'all'}]), dict(installs=[{**one, 'account': {'login': 'other'}}]),
                       dict(installs=[{**one, 'suspended_at': '2026-01-01'}]),
                       dict(repos={'total_count': 2, 'repositories': [{'id': autopublish.DIST_ID}, {'id': 5}]}),
                       dict(repos={'total_count': 1, 'repositories': [{'id': 5}]})]:
            p, calls = self.publisher(**kwargs)
            with self.subTest(kwargs=kwargs), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Stop):
                p.check()
            self.assertFalse([c for c in calls if c[0] == 'POST' and c[2] != {'permissions': {'metadata': 'read'}}])

    def test_a_token_of_another_scope_and_a_malformed_secret_are_refused(self):
        wide = {'token': 'tok', 'permissions': dict(autopublish.PERMISSIONS), 'repository_selection': 'all'}
        p, _ = self.publisher(token=wide)
        p.installation = 9
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Stop):
            p.fresh()
        for app_id, key in [('', self.KEY), ('12 3', self.KEY), ('123', 'not a key')]:
            with self.assertRaises(Stop):
                autopublish.Publisher(app_id, key)


class ActionsOffTest(unittest.TestCase):
    def witness(self, info=None, runs=0, pages=None):
        pages = {'': 200, '/actions': 404, 'ci': 200, **(pages or {})}
        info = {'id': autopublish.DIST_ID, 'private': False, **(info or {})}
        with patch.object(autopublish, 'api', side_effect=lambda path: {'total_count': runs} if '/actions/runs' in path else info), \
             patch.object(autopublish, 'page_status', side_effect=lambda repo, suffix='': pages['ci' if repo == autopublish.CI else suffix]):
            return autopublish.actions_off(Mock(dist=autopublish.DIST))

    def test_only_the_exact_picture_counts_as_off(self):
        self.assertTrue(self.witness())
        for case in [dict(runs=1), dict(info={'private': True}), dict(info={'id': 1}), dict(pages={'/actions': 200}),
                     dict(pages={'/actions': 0}), dict(pages={'/actions': 429}), dict(pages={'': 404}), dict(pages={'ci': 404})]:
            with self.subTest(case=case):
                self.assertFalse(self.witness(**case))


if __name__ == '__main__':
    unittest.main()
