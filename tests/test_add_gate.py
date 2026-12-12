"""The owner's add gate: patches added to the published build between official releases.

From the maintainer's data to the gate's candidate (hqlib.add_gate, hosted.prepare on miniature
repositories), what the verdict and the publisher accept, and that a `latest` gate afterwards
starts from the new build with no trace of the data."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from hqlib import add_gate, autopublish, hosted, publish, shadow_report
from hqlib import hosted_verdict as v
from hqlib.core import EXIT_GATE, Stop, queue_git

try:
    from test_autopublish import CONTROLLER, OBJ, RUN, SEED, TIP, AutomaticReleaseTest, Gate, sh
    from test_hq import Lab
except ImportError:   # run as tests.test_add_gate
    from tests.test_autopublish import CONTROLLER, OBJ, RUN, SEED, TIP, AutomaticReleaseTest, Gate, sh
    from tests.test_hq import Lab

OWNER, BOT = {'id': 100132710}, {'id': 41898282}
ADD = f'Shadow add v0.23.7/{OBJ}/v0.0.3/{SEED}'


class Builds(Lab):
    """Official v0.1.0, build v0.0.1 (patch a) published, and the owner's patch b on top of it."""

    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        super().setUp()
        self.root = Path(self.tmp.name)
        self.dist = self.root / 'dist.git'
        sh(self.root, 'git', 'init', '-q', '--bare', str(self.dist))
        git = self.start()
        self.add(self.port('a', {'a.txt': 'a\n', 'tests/test_a.py': 'x = 1\n'}), name='a')
        self.publish('v0.0.1', git('rev-parse', 'HEAD'))
        # An older author date, so the controller's commit (committer date = author date) is not the local one.
        old = dict(GIT_AUTHOR_DATE='2026-12-01T01:24:59+01:00')
        self.add(self.port('b', {'app.py': 'one\nB\nthree\n', 'tests/test_b.py': 'x = 2\n', 'logo.bin': '\0\1\2'},
                           base='v0.0.1', message='feat: b\n\nWhy b.\n', **old), name='b')
        self.local = git('rev-parse', 'HEAD')
        self.data = self.root / 'ci' / 'add'

    def port(self, name, files, message=None, base='v0.1.0', **env):
        wt = self.root / f'wt-{name}'
        sh(self.cfg.clone, 'git', 'worktree', 'add', '-q', '-b', f'port/{name}', str(wt), base)
        for path, text in files.items():
            self.write(wt, path, text)
        sha = self.commit(wt, message or f'fix: {name}', **env)
        sh(self.cfg.clone, 'git', 'worktree', 'remove', '--force', str(wt))
        return sha

    def publish(self, tag, commit, base='v0.1.0'):
        base_sha = self.clone('rev-parse', base + '^{commit}')
        self.clone('tag', '-a', tag, commit, '-m', f'Hermes build\n\nBase: {base} {base_sha}')
        self.clone('push', '-q', str(self.dist), f'refs/tags/{base}', f'refs/tags/{tag}')

    def obj(self, repo, tag):
        return sh(repo, 'git', 'rev-parse', 'refs/tags/' + tag)

    def pin(self, build='v0.0.1', tip=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return add_gate.pin(self.cfg, self.cfg.clone, build, tip or self.local, dist_url=str(self.dist), data=self.data)


class DataTest(Builds):
    def test_the_helper_pins_the_queue_without_touching_the_work_clone(self):
        refs = self.clone('for-each-ref')
        tip = self.pin()
        self.assertEqual(self.clone('for-each-ref'), refs)
        folder = self.data / self.obj(self.dist, 'v0.0.1')
        index = json.loads((folder / 'index.json').read_text())
        self.assertEqual((index['build'], index['seed'], index['tip'], index['base']),
                         ('v0.0.1', self.clone('rev-parse', 'v0.0.1^{commit}'), tip, self.clone('rev-parse', 'v0.1.0^{commit}')))
        self.assertEqual([r['name'] for r in index['commits']], ['01-b'])
        self.assertEqual(index['commits'][0]['date'], '2026-12-01T01:24:59+01:00')
        self.assertIn(b'GIT binary patch', (folder / '01-b.diff').read_bytes())
        # Same tree, author, date and message as the local commit; the controller's committer, at the author date.
        self.assertNotEqual(tip, self.local)
        self.assertFalse(self.clone.ok('cat-file', '-e', tip))   # written in the scratch clones only
        self.assertEqual((folder / '01-b.message').read_bytes(), self.clone('cat-file', 'commit', self.local).encode().split(b'\n\n', 1)[1] + b'\n')

    def test_the_helper_refuses_a_queue_that_is_not_the_build_plus_commits(self):
        for tip in ['v0.0.1', 'v0.1.0', 'port/a']:
            with self.subTest(tip=tip), self.assertRaises(Stop):
                self.pin(tip=tip)
        with self.assertRaises(Stop):
            self.pin(build='v0.1.0')

    def replay(self, base=None, seed=None, build='v0.0.1'):
        folder = self.data / self.obj(self.dist, 'v0.0.1')
        git = queue_git(self.cfg)
        git('checkout', '-q', '--detach', 'v0.0.1')
        seed = seed or git('rev-parse', 'HEAD')
        return add_gate.replay(git, self.cfg, folder, build, base or git('rev-parse', 'v0.1.0^{commit}'), seed)

    def test_the_replay_ends_on_the_pinned_commit_or_not_at_all(self):
        tip = self.pin()
        self.assertEqual(self.replay(), tip)
        folder = self.data / self.obj(self.dist, 'v0.0.1')
        index = json.loads((folder / 'index.json').read_text())
        saved = {p.name: p.read_bytes() for p in folder.iterdir()}

        def restore():
            for name, data in saved.items():
                (folder / name).write_bytes(data)
        cases = [('index.json', json.dumps({**index, 'tip': '0' * 40}).encode(), 'pins 0000'),
                 ('01-b.message', saved['01-b.message'] + b'more\n', 'the reviewed data pins'),
                 ('01-b.diff', saved['01-b.diff'].replace(b'+B', b'+C'), 'the reviewed data pins'),
                 ('01-b.diff', saved['01-b.diff'].replace(b' one\n', b' ONE\n'), 'command failed'),   # no fuzz
                 ('index.json', json.dumps({**index, 'commits': [{**index['commits'][0], 'date': '2026-12-02T01:24:59+01:00'}]}).encode(),
                  'the reviewed data pins'),
                 ('index.json', json.dumps({**index, 'extra': 1}).encode(), 'malformed index'),
                 ('index.json', b'not json', 'unreadable index')]
        for name, data, error in cases:
            restore()
            (folder / name).write_bytes(data)
            with self.subTest(name=name, error=error), self.assertRaisesRegex(Stop, error):
                self.replay()
        restore()
        for kwargs in [dict(seed='1' * 40), dict(base='1' * 40), dict(build='v0.0.2')]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(Stop, 'another build'):
                self.replay(**kwargs)
        shutil.rmtree(folder)
        with self.assertRaisesRegex(Stop, 'no reviewed add data'):
            self.replay()


class PrepareTest(Builds):
    """hosted.prepare on the miniature repositories: GitHub's URLs point at local ones."""

    def setUp(self):
        super().setUp()
        self.official, self.latest = 'v0.1.0', 'v0.0.1'
        gh = self.root / 'gh'
        (gh / 'up').mkdir(parents=True)
        (gh / 'me').mkdir()
        (gh / 'up' / 'hermes.git').symlink_to(self.up)
        (gh / 'me' / 'dist.git').symlink_to(self.dist)
        env = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.file://{gh}/.insteadOf',
               'GIT_CONFIG_VALUE_0': 'https://github.com/'}
        for p in (patch.dict(os.environ, env), patch.object(hosted, 'load_config', return_value=self.cfg),
                  patch.object(hosted, 'stable', side_effect=lambda repo, endpoint, _: (
                      self.official if repo == self.cfg.upstream else self.latest) if endpoint == 'latest' else endpoint[5:]),
                  patch.object(hosted, 'tag_pin', side_effect=lambda repo, tag: self.obj(
                      self.up if repo == self.cfg.upstream else self.dist, tag)),
                  patch.object(hosted.repairs, 'approved', return_value=[]),
                  patch.object(add_gate, 'DATA', self.data), contextlib.redirect_stdout(io.StringIO())):
            self.enterContext(p)

    def pinned(self):
        return '/'.join([self.official, self.obj(self.up, self.official), self.latest, self.obj(self.dist, self.latest)])

    def prepare(self, mode, pin=''):
        work = Path(tempfile.mkdtemp(dir=self.root))
        cwd = os.getcwd()
        os.chdir(work)
        try:
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(work / 'out'), 'POLL_PIN': pin}):
                hosted.prepare(mode)
        finally:
            os.chdir(cwd)
        facts = dict(line.split('=', 1) for line in (work / 'out').read_text().splitlines())
        self.source = hosted.Git(work / 'source')
        return facts

    def release2(self):
        self.write(self.up, 'new.txt', 'upstream\n')
        self.commit(self.up, 'release 2')
        sh(self.up, 'git', 'tag', '-a', 'v0.2.0', '-m', 'v0.2.0')
        self.official = 'v0.2.0'

    def slugs(self, facts):
        return [p.slug for p in hosted.queue.patches(self.source, facts['base'], facts['tip'])]

    def test_an_add_gate_tests_exactly_the_pinned_candidate(self):
        tip = self.pin()
        facts = self.prepare('add', self.pinned())
        self.assertEqual((facts['tip'], facts['build'], facts['base_tag'], facts['seed_object'], facts['base_object']),
                         (tip, 'v0.0.1', 'v0.1.0', self.obj(self.dist, 'v0.0.1'), self.obj(self.up, 'v0.1.0')))
        self.assertEqual(self.slugs(facts), ['a', 'b'])
        self.assertEqual(self.source('show', '-s', '--format=%cn <%ce> %cI|%aI', tip),
                         'Me <me@example.org> 2026-12-01T01:24:59+01:00|2026-12-01T01:24:59+01:00')
        bundle = (self.source.cwd.parent / 'candidate.bundle').read_bytes()
        self.assertIn(f'{tip} refs/heads/candidate'.encode(), bundle.partition(b'\n\n')[0])

    def test_an_add_gate_refuses_before_any_test(self):
        self.pin()
        with self.assertRaisesRegex(ValueError, 'names the releases'):
            self.prepare('add')
        with self.assertRaisesRegex(ValueError, 'release changed'):
            self.prepare('add', self.pinned().replace('v0.0.1', 'v0.0.2'))
        folder = self.data / self.obj(self.dist, 'v0.0.1')
        index = json.loads((folder / 'index.json').read_text())
        (folder / 'index.json').write_text(json.dumps({**index, 'tip': '0' * 40}))
        with self.assertRaisesRegex(Stop, 'the reviewed data pins'):
            self.prepare('add', self.pinned())
        shutil.rmtree(folder)
        with self.assertRaisesRegex(Stop, 'no reviewed add data for v0.0.1'):
            self.prepare('add', self.pinned())

    def test_a_newer_official_release_is_a_latest_gate_not_an_add_gate(self):
        self.pin()
        self.release2()
        with self.assertRaisesRegex(Stop, 'not on the newest official release v0.2.0: dispatch mode latest'):
            self.prepare('add', self.pinned())
        # The latest gate decides as before: it replays the build, and the add data is not read.
        with patch.object(add_gate, 'replay', side_effect=AssertionError):
            facts = self.prepare('latest', self.pinned())
        self.assertEqual((self.slugs(facts), facts['base_tag'], facts['build']), (['a'], 'v0.2.0', 'v0.0.1'))

    def test_after_the_add_release_the_next_latest_gate_starts_from_the_new_build(self):
        tip = self.pin()
        facts = self.prepare('add', self.pinned())
        self.clone('fetch', '-q', str(self.source.cwd), 'refs/heads/candidate:refs/heads/published')
        self.publish('v0.0.2', tip)
        self.latest = 'v0.0.2'
        # The data names v0.0.1's tag object: a second add gate on the new build finds none.
        with self.assertRaisesRegex(Stop, 'no reviewed add data for v0.0.2'):
            self.prepare('add', self.pinned())
        self.release2()
        with patch.object(add_gate, 'replay', side_effect=AssertionError):
            facts = self.prepare('latest', self.pinned())
        self.assertEqual((self.slugs(facts), facts['build']), (['a', 'b'], 'v0.0.2'))
        self.assertEqual(self.source('show', f"{facts['tip']}:app.py"), 'one\nB\nthree')
        self.assertTrue(self.source.ok('merge-base', '--is-ancestor', 'v0.2.0', facts['tip']))


class AddVerdictTest(unittest.TestCase):
    """An add gate is verified like a latest gate, with its own dispatcher and job set."""

    def gate(self, title=ADD, actor=OWNER, trigger=OWNER, handoff='skipped'):
        gate = Gate()
        gate.run.update(display_title=title, actor=actor, triggering_actor=trigger)
        next(j for j in gate.jobs if j['name'] == 'handoff')['conclusion'] = handoff
        return gate

    def candidate(self, gate):
        with patch.object(v, '_get', side_effect=gate.fetch):
            return v.candidate(RUN, CONTROLLER)

    def test_the_owners_add_gate(self):
        verdict, _ = self.candidate(self.gate())
        self.assertEqual((verdict['mode'], verdict['build'], verdict['seed_object'], verdict['tip']), ('add', 'v0.0.3', SEED, TIP))
        latest, _ = self.candidate(self.gate(title=ADD.replace('add', 'latest'), actor=BOT, trigger=BOT, handoff='success'))
        self.assertNotIn('mode', latest)

    def test_refusals(self):
        cases = [dict(actor=BOT), dict(trigger=BOT), dict(actor=BOT, trigger=BOT), dict(trigger={'id': 7}),
                 dict(handoff='success'),                                            # an add gate hands itself to nobody
                 dict(title=ADD.replace('add', 'latest')),                           # a latest title with the add job set
                 dict(title=ADD.replace('Shadow add', 'Shadow  add')), dict(title=ADD + '/x'), dict(title='Shadow add ')]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(Stop) as stop:
                self.candidate(self.gate(**case))
            self.assertEqual(stop.exception.code, EXIT_GATE)
        for name in ('incident', 'alert', 'receipt', 'handoff-alert'):
            gate = self.gate()
            next(j for j in gate.jobs if j['name'] == name)['conclusion'] = 'success'
            with self.subTest(name=name), self.assertRaises(Stop):
                self.candidate(gate)
        gate = self.gate()
        gate.facts.update(build='v0.0.2')
        gate.pack()
        with self.assertRaises(Stop):
            self.candidate(gate)


class AddDecideTest(unittest.TestCase):
    def setUp(self):
        autopublish.named.clear()
        self.addCleanup(autopublish.named.clear)

    def decide(self, *, title=ADD, me=(OWNER, OWNER), official='v0.23.7', official_object=OBJ, latest='v0.0.3',
               fork_base='v0.23.7', commits=None, tools=CONTROLLER, mode='add'):
        commits = {'v0.0.3': 'f' * 40, **(commits or {})}
        gate = {'path': '.github/workflows/shadow.yml', 'conclusion': 'success', 'display_title': title,
                'head_sha': CONTROLLER, 'status': 'completed'}

        def api(path):
            if '/workflows/publish.yml/runs?' in path:
                return {'workflow_runs': []}
            if path.endswith(f'/actions/runs/{RUN}'):
                return gate
            if path.endswith('/actions/runs/900'):
                return {'actor': me[0], 'triggering_actor': me[1]}
            if path.endswith('/git/ref/heads/tools'):
                return {'object': {'sha': tools}}
            return {'sha': commits[path.rsplit('/', 1)[1]]}
        verdict = dict(base_tag='v0.23.7', build='v0.0.3', base_object=OBJ, seed_object=SEED, tip=TIP, base_sha='b' * 40,
                       **({'mode': mode} if mode else {}))
        cfg = Mock(dist=autopublish.DIST, upstream=autopublish.UPSTREAM)
        with tempfile.NamedTemporaryFile('r') as out, patch.dict(os.environ, {'GITHUB_OUTPUT': out.name, 'GITHUB_RUN_ID': '900'}), \
             patch.object(autopublish, 'api', side_effect=api), \
             patch.object(autopublish, 'stable', side_effect=lambda repo, *_: official if repo == autopublish.UPSTREAM else latest), \
             patch.object(autopublish, 'tag_pin', side_effect=lambda repo, tag: official_object if repo == autopublish.UPSTREAM else SEED), \
             patch.object(autopublish, 'build_base', return_value=fork_base), \
             patch.object(autopublish.hosted_verdict, 'candidate', return_value=(verdict, b'bundle')):
            return autopublish.decide(cfg, RUN, CONTROLLER, True)

    def test_the_owner_publishes_a_green_add_gate(self):
        verdict, bundle = self.decide()
        self.assertEqual((verdict['tip'], verdict['mode'], bundle), (TIP, 'add', b'bundle'))
        # An interrupted publication of this very candidate is continued.
        self.assertEqual(self.decide(latest='v0.0.4', commits={'v0.0.4': TIP})[0]['tip'], TIP)

    def test_only_the_owners_own_dispatch_publishes_it(self):
        for me in [(BOT, BOT), (OWNER, BOT), (BOT, OWNER), ({'id': 7}, OWNER)]:
            with self.subTest(me=me), self.assertRaisesRegex(Stop, 'only the owner publishes it'):
                self.decide(me=me)

    def test_refusals(self):
        skips = [(dict(official='v0.23.8'), 'now v0.23.8'), (dict(tools='f' * 40), 'controller changed'),
                 # a second add gate on the same build, after the first was published
                 (dict(latest='v0.0.4', commits={'v0.0.4': '9' * 40}), 'v0.0.4 was published since')]
        for case, text in skips:
            with self.subTest(case=case), self.assertRaisesRegex(autopublish.Skip, text):
                self.decide(**case)
        for case in [dict(official_object='0' * 40), dict(fork_base='v0.23.6'), dict(commits={'v0.0.3': TIP})]:
            with self.subTest(case=case), self.assertRaises(Stop) as stop:
                self.decide(**case)
            self.assertNotIsInstance(stop.exception, autopublish.Skip)
        # The latest path is unchanged: a latest gate for a build already on that release is not published.
        with self.assertRaisesRegex(autopublish.Skip, 'already built on v0.23.7'):
            self.decide(title=ADD.replace('Shadow add', 'Shadow latest'), mode=None)


class AddReleaseTest(AutomaticReleaseTest):
    """publish.release for an add verdict: the next number on the same official release. The
    inherited tests run again here unchanged, now with patch b in the queue."""

    def setUp(self):
        super().setUp()
        # Back to v0.0.1 on v0.1.0 plus the owner's patch b: no new official release.
        self.git('reset', '-q', '--hard', 'v0.0.1')
        b = self.port('b', {'b.txt': 'b\n', 'tests/test_b.py': 'x = 2\n'})
        from hqlib import ops
        ops.add(self.cfg, [b], name='b', base=None, no_test=None, commit=True, abort=False)
        self.tip = self.git('rev-parse', 'HEAD')
        self.verdict.update(tip=self.tip, base_tag='v0.1.0', base_object=self.clone('rev-parse', 'refs/tags/v0.1.0'), mode='add')

    def test_publishes_the_next_build_like_a_manual_release(self):
        state = self.release()
        self.assertEqual((state['tag'], state['title'], state['previous']), ('v0.0.2', 'Hermes 0.1.0-fork.2 (2 patches)', 'v0.0.1'))
        self.assertEqual((self.tags(), self.github.latest), (['v0.0.1', 'v0.0.2'], 'v0.0.2'))
        self.assertEqual(sh(self.dist, 'git', 'rev-parse', 'v0.0.2^{commit}'), self.tip)
        message = sh(self.dist, 'git', 'tag', '-l', '--format=%(contents)', 'v0.0.2')
        self.assertIn(f"Base: v0.1.0 {self.clone('rev-parse', 'v0.1.0^{commit}')}", message)
        body = self.github.releases['v0.0.2']['body']
        self.assertIn('Official Hermes Agent v0.1.0', body)
        self.assertIn('## Since build 1\n\n- Added: fix: b\n', body)
        self.assertIn('- fix: b · this fork\n', body)
        self.assertNotIn('local', body)
        patches = (Path(self.tmp.name) / 'out' / 'PATCHES.md').read_text()
        self.assertIn('| fix: b | this fork |', patches)
        self.assertIn('Official Hermes Agent v0.1.0 plus 2 patches', patches)
        self.assertEqual([call.args[1:] for call in self.dispatch.call_args_list], [('candidate', CONTROLLER), ('published', CONTROLLER)])
        self.assertEqual(self.dispatch.call_args_list[0].args[0]['previous'], 'v0.0.1')

    def test_a_new_runner_continues_the_same_number_at_every_stage(self):
        with patch.object(publish, 'run', side_effect=Stop('network')), self.assertRaisesRegex(Stop, 'network'):
            self.release()
        self.new_runner()
        state = self.release()
        self.assertEqual((state['tag'], self.tags(), self.github.latest), ('v0.0.2', ['v0.0.1', 'v0.0.2'], 'v0.0.2'))
        self.assertEqual(self.github.releases['v0.0.2']['title'], 'Hermes 0.1.0-fork.2 (2 patches)')

    def test_refuses_when_the_gate_no_longer_describes_the_next_build(self):
        for change in [dict(seed_object='0' * 40), dict(base_object='0' * 40), dict(build='v0.0.9')]:
            with self.subTest(change=change), patch.dict(self.verdict, change), self.assertRaises(Stop):
                publish.release(self.cfg, self.git, ci_run='77', controller=CONTROLLER)
        self.assertEqual(self.tags(), ['v0.0.1'])

    def test_a_candidate_that_does_not_extend_the_build_is_refused(self):
        self.git('reset', '-q', '--hard', 'v0.1.0')
        self.add(self.port('c', {'c.txt': 'c\n', 'tests/test_c.py': 'x = 3\n'}), name='c')
        self.verdict.update(tip=self.git('rev-parse', 'HEAD'))
        with self.assertRaisesRegex(Stop, 'the add gate does not describe the next build after v0.0.1'):
            self.release()
        self.assertEqual(self.tags(), ['v0.0.1'])

    def test_a_latest_verdict_for_the_same_official_release_is_still_refused(self):
        del self.verdict['mode']
        with self.assertRaisesRegex(Stop, 'follows a new official release'):
            self.release()
        self.assertEqual(self.tags(), ['v0.0.1'])

    def test_a_build_already_on_this_official_release_is_not_published_again(self):
        self.release()
        self.clone('tag', '-d', 'v0.0.2')   # a new runner
        # A second add gate on v0.0.1, after the first one became v0.0.2: it no longer adds to the latest build.
        self.git('reset', '-q', '--hard', 'v0.0.1')
        self.add(self.port('c', {'c.txt': 'c\n', 'tests/test_c.py': 'x = 3\n'}), name='c')
        self.verdict.update(tip=self.git('rev-parse', 'HEAD'))
        with self.assertRaisesRegex(Stop, 'the add gate does not describe the next build after v0.0.2'):
            self.release()
        self.assertEqual((self.tags(), self.github.latest), (['v0.0.1', 'v0.0.2'], 'v0.0.2'))


class ReportTest(unittest.TestCase):
    def test_a_red_add_gate_opens_no_issue_and_wakes_nobody(self):
        run = dict(id=RUN, run_attempt=1, conclusion='failure', display_title=ADD)
        with patch.object(shadow_report, 'trusted_run', return_value=run), \
             patch.object(shadow_report, 'gather', side_effect=AssertionError), \
             patch.object(shadow_report.sp, 'check_output', side_effect=AssertionError), \
             patch.dict(os.environ, {'GITHUB_REPOSITORY': v.REPO}), contextlib.redirect_stdout(io.StringIO()):
            shadow_report.report()
        self.assertEqual([shadow_report.mode_of(dict(display_title=t)) for t in
                          (ADD, ADD.replace('add', 'latest'), 'Shadow fixture cold', 'Shadow broken ', 'Poll')],
                         ['add', 'latest', 'fixture', 'broken', 'poll'])


class WorkflowTest(unittest.TestCase):
    """The add mode as wired (plain text: the runner's Python has no YAML module)."""

    def test_the_owner_alone_dispatches_it_and_nothing_follows_it(self):
        root = Path(__file__).resolve().parents[1]
        gate = (root / '.github' / 'workflows' / 'shadow.yml').read_text()
        self.assertIn('options: [fixture, broken, latest, add]', gate)
        self.assertIn("run-name: Shadow ${{ inputs.mode }} ${{ inputs.mode == 'fixture' && (inputs.warm && 'warm' || 'cold') || inputs.pin }}", gate)
        self.assertIn("(github.actor_id == '100132710' || (github.actor == 'github-actions[bot]' && inputs.mode == 'latest'))", gate)
        jobs = {name: gate.split(f'\n  {name}:\n')[1].split('\n    steps:')[0]
                for name in ('handoff', 'handoff-alert', 'incident', 'alert', 'receipt')}
        for name in ('handoff', 'handoff-alert', 'incident'):
            self.assertRegex(jobs[name], r"(?m)^    if: .* && inputs\.mode != 'add'$", name)
        # The phone alert and the repair request follow the incident job only.
        self.assertIn("if: always() && needs.incident.outputs.alert != ''", jobs['alert'])
        self.assertIn("if: always() && needs.incident.outputs.issue != ''", jobs['receipt'])
        rehearse = (root / 'ci' / 'rehearse.sh').read_text()
        self.assertIn('if [[ $MODE == latest || $MODE == add ]]; then\n  prev=$BUILD; prev_object=$SEED_OBJECT; tag=v0.0.$((${BUILD##*.}+1))', rehearse)


if __name__ == '__main__':
    unittest.main()
