"""hq on a miniature upstream: start a queue, add, conflict and continue, remove, replay, gates.

Run: python3 -m unittest discover -s tests   (stdlib only; makes its repositories in a temp dir)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from typing import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hqlib import evidence, lab, ops, publish  # noqa: E402
from hqlib import queue as q  # noqa: E402
from hqlib.core import (EXIT_CONFLICT, EXIT_DECIDE, QUEUE, Config, Git, Stop, base_of, clone_git,  # noqa: E402
                        official_tags, queue_git)

CONTRACT = {"methods": [{"name": "chat.send", "params": [{"name": "text"}]}],
            "components": {"schemas": {"Msg": {"properties": {"id": {}}, "required": ["id"]}}}}


def sh(cwd, *args, **env):
    import os
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=True, env={**os.environ, **env}).stdout.strip()


class Lab(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.up = root / "upstream"
        self.up.mkdir()
        sh(self.up, "git", "init", "-q", "-b", "main")
        for key, value in (("user.name", "Up"), ("user.email", "up@example.org"), ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            sh(self.up, "git", "config", key, value)
        self.write(self.up, "app.py", "one\ntwo\nthree\n")
        self.write(self.up, "tests/test_app.py", "def test_ok():\n    assert True\n")
        self.write(self.up, "ver.py", 'SCHEMA_VERSION = 3\n')
        self.write(self.up, "contract.json", json.dumps(CONTRACT))
        self.commit(self.up, "release 1")
        sh(self.up, "git", "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        sh(self.up, "git", "tag", "-a", "v2026.1.1", "-m", "calver, not a stable tag")
        self.cfg = Config(
            upstream="up/hermes", dist="me/dist", name="Me", email="me@example.org",
            attribution=[r"(?i)co-authored-by:.*robot"], forbidden=["/home/secret"],
            constants=[{"name": "schema", "file": "ver.py", "regex": r"^SCHEMA_VERSION\s*=\s*(\d+)"}],
            frozen=["migrations/*"], watched=["ver.py"], contract="contract.json",
            clone=root / "clone", work=root / "work")
        sh(root, "git", "clone", "-q", str(self.up), str(self.cfg.clone))
        self.clone = clone_git(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, repo, path, text):
        target = Path(repo) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, repo, message, **env):
        sh(repo, "git", "add", "-A")
        sh(repo, "git", "commit", "-q", "-m", message, **env)
        return sh(repo, "git", "rev-parse", "HEAD")

    def port(self, name, files: dict, message=None, base="v0.1.0"):
        """A finished release-shaped commit on its own branch in the work clone, like a hand port."""
        wt = Path(self.tmp.name) / f"wt-{name}"
        sh(self.cfg.clone, "git", "worktree", "add", "-q", "-b", f"port/{name}", str(wt), base)
        for path, text in files.items():
            self.write(wt, path, text)
        sha = self.commit(wt, message or f"fix: {name}")
        sh(self.cfg.clone, "git", "worktree", "remove", "--force", str(wt))
        return sha

    def start(self):
        ops.sync(self.cfg, None, abort=False)
        return queue_git(self.cfg)

    def add(self, *revs, **kw):
        args = dict(name=None, base=None, no_test=None, commit=True, abort=False)
        args.update(kw)
        ops.add(self.cfg, list(revs), **args)

    def queue(self):
        return q.load(queue_git(self.cfg), "HEAD")


class TestQueue(Lab):
    def test_start_picks_the_newest_stable_tag_and_ignores_calver(self):
        self.start()
        self.assertEqual(official_tags(self.clone), ["v0.1.0"])
        base, patches = self.queue()
        self.assertEqual((base, patches), ("v0.1.0", []))

    def test_add_keeps_author_sets_committer_and_normalises_trailers(self):
        self.start()
        sha = self.port("first", {"app.py": "one\nTWO\nthree\n", "tests/test_first.py": "def test_x():\n    assert 1\n"},
                        message="fix: first\n\nWhy.\n\nSource: https://github.com/up/hermes/pull/42\nSource-Head: abc123\n")
        sh(self.cfg.clone, "git", "commit", "--amend", "-q", "--no-edit", "--author", "Other <o@example.org>", "--allow-empty")
        self.add(sha, name="first")
        base, patches = self.queue()
        patch = patches[0]
        self.assertEqual((patch.slug, patch.sources, patch.test), ("first", ["#42 abc123"], "red"))
        self.assertEqual(patch.committer, "Me <me@example.org>")
        self.assertIn("Why.", patch.body)
        self.assertNotIn("Source-Head", patch.body.replace("Fork-Source", ""))
        self.assertEqual(q.shape_problems(queue_git(self.cfg), self.cfg, base, "HEAD", patches), [])

    def test_a_patch_without_tests_needs_a_stated_reason(self):
        self.start()
        sha = self.port("docs", {"README": "hello\n"})
        with self.assertRaises(Stop):
            self.add(sha, name="docs")
        self.add(sha, name="docs", no_test="documentation only")
        self.assertEqual(self.queue()[1][0].test_reason, "documentation only")

    def test_conflict_stops_with_exit_2_and_continues_after_resolution(self):
        git = self.start()
        a = self.port("a", {"app.py": "one\nA\nthree\n", "tests/test_a.py": "x = 1\n"})
        b = self.port("b", {"app.py": "one\nB\nthree\n", "tests/test_b.py": "x = 1\n"})
        self.add(a, name="a")
        with self.assertRaises(Stop) as stop:
            self.add(b, name="b")
        self.assertEqual(stop.exception.code, EXIT_CONFLICT)
        self.assertIn("app.py", str(stop.exception))
        with self.assertRaises(Stop):          # another command refuses while this one is open
            ops.remove(self.cfg, "a", "x")
        self.write(self.cfg.worktree, "app.py", "one\nA and B\nthree\n")
        git("add", "app.py")
        self.add()                             # the same command again continues
        base, patches = self.queue()
        self.assertEqual([p.slug for p in patches], ["a", "b"])
        self.assertEqual(patches[1].test, "red")
        self.assertEqual((self.cfg.worktree / "app.py").read_text(), "one\nA and B\nthree\n")

    def test_abort_restores_the_queue(self):
        self.start()
        a = self.port("a", {"app.py": "one\nA\nthree\n", "tests/test_a.py": "x = 1\n"})
        b = self.port("b", {"app.py": "one\nB\nthree\n", "tests/test_b.py": "x = 1\n"})
        self.add(a, name="a")
        with self.assertRaises(Stop):
            self.add(b, name="b")
        self.add(abort=True)
        self.assertEqual([p.slug for p in self.queue()[1]], ["a"])
        self.assertEqual(queue_git(self.cfg)("status", "--porcelain"), "")

    def test_remove_drops_one_commit_and_records_why(self):
        self.start()
        a = self.port("a", {"a.txt": "a\n", "tests/test_a.py": "x = 1\n"})
        self.port("b", {"b.txt": "b\n", "tests/test_b.py": "x = 1\n"})
        self.add("port/a", "port/b")           # port/<name> names the patch
        with self.assertRaises(Stop):
            self.add(a, name="a")              # already in
        ops.remove(self.cfg, "a", "upstream fixed it")
        self.assertEqual([p.slug for p in self.queue()[1]], ["b"])
        self.assertFalse((self.cfg.worktree / "a.txt").exists())
        removed = json.loads(ops.removed_file(self.cfg).read_text())
        self.assertEqual((removed[0]["slug"], removed[0]["reason"]), ("a", "upstream fixed it"))


class TestFailureSignature(unittest.TestCase):
    def test_a_memory_address_does_not_make_the_same_failure_another_one(self):
        from hqlib import hosted

        line = "E        +  where True = <function version_satisfies at 0x%s>('>=v0.27.0', '1.0.0')"
        self.assertEqual(hosted.ADDRESS.sub('0x', line % '7f2f4b118e00'), hosted.ADDRESS.sub('0x', line % '7fe864c6c460'))
        self.assertNotEqual(hosted.ADDRESS.sub('0x', line % '7f2f4b118e00'),
                            hosted.ADDRESS.sub('0x', (line % '7f2f4b118e00').replace('1.0.0', '1.0.1')))

    def test_the_random_folder_of_one_attempt_does_not_make_the_same_failure_another_one(self):
        from hqlib import hosted

        line = "E  AssertionError: assert 'a' in 'fatal: /var/tmp/hermes-pytest-1001/r-%s/pytest/test_x0/orphan/.git'"
        one = hosted.failure_line(line % 'jv13_zss')
        self.assertEqual(one, hosted.failure_line(line % 'm2cnji3l'))
        for other in [(line % 'm2cnji3l').replace('orphan', 'other'), (line % 'm2cnji3l').replace('fatal', 'error'),
                      (line % 'm2cnji3l').replace('test_x0', 'test_y0'), (line % 'm2cnji3l').replace('/r-', '/p-'),
                      (line % 'm2cnji3l').replace('/var/tmp/hermes-pytest-1001', '/srv/data')]:
            with self.subTest(other=other):
                self.assertNotEqual(one, hosted.failure_line(other))


class TestIsolatedRetry(unittest.TestCase):
    def test_a_file_red_alone_on_official_too_must_pass_the_way_official_ci_runs_it(self):
        from hqlib import hosted
        path = 'tests/gateway/test_shutdown_spool_limits.py'
        peers = hosted.OFFICIAL_POOL[path]
        self.assertEqual(list(hosted.OFFICIAL_POOL), [path])

        def red(size, name='test_memory', kind='assert'):
            return kind, (f'E       AssertionError: recovery retained {size} bytes',
                          f'FAILED {path}::{name} - AssertionError: recovery retained {size} bytes')
        green, still_red = ({}, [*peers, path]), ({path: red(9)}, [*peers, path])
        for name, args, pooled, ok, ran in [
                ('passes in the pool', (path, red(2), red(1)), green, True, True),
                ('red in the pool', (path, red(2), red(1)), still_red, False, True),
                ('a neighbour is red', (path, red(2), red(1)), ({peers[0]: red(9)}, []), False, True),
                ('official is green alone', (path, red(2), None), green, False, False),
                ('another test', (path, red(2, 'test_other'), red(1)), green, False, False),
                ('another kind', (path, red(2, kind='timeout'), red(1)), green, False, False),
                ('no named test', (path, ('assert', ()), ('assert', ())), green, False, False),
                ('another file', ('tests/gateway/test_other.py', red(2), red(1)), green, False, False)]:
            with self.subTest(name), patch.object(hosted, 'python_files', return_value=pooled) as run:
                self.assertIs(hosted.passes_as_official_ci(*args), ok)
                self.assertEqual(run.call_args_list, [call([*peers, path], pooled=True)] if ran else [])

    def test_a_file_is_only_cleared_when_it_passes_alone_every_time(self):
        from hqlib import hosted

        for outcomes, cleared, runs in [([{}, {}], True, 2), ([{'a': ('x',)}, {}], False, 1), ([{}, {'a': ('x',)}], False, 2)]:
            run = Mock(side_effect=outcomes)
            with self.subTest(outcomes=outcomes), patch('builtins.print'):
                self.assertIs(hosted.passes_alone(run, 'apps/desktop/src/a.test.tsx'), cleared)
                self.assertEqual(run.call_count, runs)


class TestDesktopShards(unittest.TestCase):
    def suite(self, root, reports, listed=None):
        """Run hosted.js_suite on canned vitest reports, one (exit code, {file: status}) per run."""
        import os
        from hqlib import hosted
        calls, queue_, real = [], list(reports), subprocess.run
        with tempfile.TemporaryDirectory() as d:
            top = Path(d).resolve()
            (top / root).mkdir(parents=True)

            def run(argv, **kwargs):
                if argv[0] != 'pnpm':
                    return real(argv, **kwargs)
                if 'list' in argv:
                    names = listed if listed is not None else sorted({f for _, files in reports for f in files})
                    out = next(a for a in argv if a.startswith('--json=')).partition('=')[2]
                    Path(out).write_text(json.dumps([{'file': str(top / root / f)} for f in names]))
                    return Mock(returncode=0)
                calls.append(argv)
                rc, files = queue_.pop(0)
                rows = [{'name': str(top / root / f), 'status': status if status == 'failed' else 'passed', 'message': '',
                         'assertionResults': [{'status': status, 'fullName': f + ' case', 'title': 'case'}] if status else []}
                        for f, status in files.items()]
                out = next(a for a in argv if a.startswith('--outputFile=')).partition('=')[2]
                Path(out).write_text(json.dumps({'success': rc == 0, 'numPassedTests': 1, 'testResults': rows}))
                return Mock(returncode=rc)
            before = os.getcwd()
            os.chdir(top)
            try:
                with patch.object(hosted.sp, 'run', side_effect=run):
                    return hosted.js_suite(root), calls
            finally:
                os.chdir(before)

    def test_the_desktop_suite_runs_every_shard_and_keeps_each_failure(self):
        red, calls = self.suite('apps/desktop', [(1, {'src/a.test.ts': 'failed'}), (1, {'src/b.test.ts': 'failed'})])
        self.assertEqual([[a for a in c if a.startswith('--shard')] for c in calls], [['--shard=1/2'], ['--shard=2/2']])
        self.assertEqual(red, {'apps/desktop/src/a.test.ts': ('src/a.test.ts case',),
                               'apps/desktop/src/b.test.ts': ('src/b.test.ts case',)})

    def test_a_shard_that_crashed_repeated_or_ran_nothing_is_no_evidence(self):
        good = (0, {'src/a.test.ts': 'passed'})
        for second in ((1, {'src/b.test.ts': 'passed'}), good, (0, {})):
            with self.subTest(second=second), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.suite('apps/desktop', [good, second])

    def test_a_file_lost_in_a_crash_is_not_hidden_by_another_red_test(self):
        for files in ({'src/a.test.ts': 'failed', 'src/lost.test.ts': 'pending'},
                      {'src/a.test.ts': 'failed', 'src/lost.test.ts': None}):
            with self.subTest(files=files), self.assertRaisesRegex(ValueError, r'never finished: lost\.test\.ts'):
                self.suite('apps/desktop', [(1, files), (0, {'src/b.test.ts': 'passed'})])

    def test_a_file_in_no_report_is_not_hidden_by_another_red_test(self):
        reports = [(1, {'src/a.test.ts': 'failed'}), (0, {'src/b.test.ts': 'passed'})]
        for listed in (['src/a.test.ts', 'src/b.test.ts', 'src/gone.test.ts'], []):
            with self.subTest(listed=listed), self.assertRaisesRegex(ValueError, 'never ran or are unknown'):
                self.suite('apps/desktop', reports, listed)
        with self.assertRaisesRegex(ValueError, 'never ran or are unknown: src/gone'):
            self.suite('web', [(0, {'src/a.test.ts': 'passed'})], ['src/a.test.ts', 'src/gone.test.ts'])

    def test_the_other_roots_run_whole(self):
        red, calls = self.suite('web', [(0, {'src/a.test.ts': 'passed'})])
        self.assertEqual((red, len(calls)), ({}, 1))
        self.assertFalse([a for a in calls[0] if a.startswith('--shard')])


class TestReplay(Lab):
    def test_only_the_reviewed_goal_patch_retires_on_the_exact_release_pair(self):
        from hqlib import hosted

        base = '0d1146454c1f98757ec420f14ab480c29dc8367e'
        seed = 'fb026abff611e005822120608fca049a4da2ca0c'
        goal = '5798b7f16d84551286c47b290403cb8182f7a554'
        self.assertTrue(hosted.retired(base, seed, goal))
        for args in [('0' * 40, seed, goal), (base, '0' * 40, goal), (base, seed, '0' * 40)]:
            with self.subTest(args=args):
                self.assertFalse(hosted.retired(*args))

    def test_only_the_three_persistent_follow_ups_retire_on_the_v1_0_6_pair(self):
        from hqlib import hosted

        base = 'bfc3c81caa2837c53baa6930c3c9a458b1c0acc0'
        seed = '45bd20e8b3263f3425668ab3452dade275a163ed'
        gone = ['93737cd6af2aa2c2188527e1d644ec274545f8be', '8b6566003816acd8d4a893d57acae1d5c876f06a',
                '340a797c07292c1cba327aaeddcd46f0dce98a0e']
        for patch_sha in gone:
            with self.subTest(patch=patch_sha):
                self.assertTrue(hosted.retired(base, seed, patch_sha))
                for args in [('0' * 40, seed, patch_sha), (base, '0' * 40, patch_sha),
                             ('0d1146454c1f98757ec420f14ab480c29dc8367e', seed, patch_sha)]:
                    self.assertFalse(hosted.retired(*args))
        # The narrowed patch itself and every other published patch are replayed.
        self.assertFalse(hosted.retired(base, seed, 'ebf6463f41d179b941adb1c3473766744dc932ee'))
        self.assertEqual(sum(1 for key in hosted.RETIRED if key[:2] == (base, seed)), 3)
        self.assertTrue(all(isinstance(why, str) and why.strip() for why in hosted.RETIRED.values()))

    def test_only_the_four_persistent_fixes_official_merged_retire_on_the_v1_1_2_pair(self):
        from hqlib import hosted

        base = 'd8778557d325ba4ad5c7da02ec9717c7e7b72e66'
        seed = 'c1def060b9024535d38b31a796a7678b2b2dfff9'
        gone = ['c139af34cfe883a14ce27d176606efb4c07bfbdb',
                '4feee8ca9d12cda02dfdd3ae191d8964d234b695',
                '81937069d841f75b512440ac3e314a023301fec8',
                '58438d751a9944c04f41737d53d08b42f18dc1b5']
        for patch_sha in gone:
            with self.subTest(patch=patch_sha):
                self.assertTrue(hosted.retired(base, seed, patch_sha))
                for args in [('0' * 40, seed, patch_sha), (base, '0' * 40, patch_sha),
                             ('4f19896848cf7d09d934ec99c12f1c2e6c7de6ec', seed, patch_sha)]:
                    self.assertFalse(hosted.retired(*args))
        self.assertFalse(hosted.retired(base, seed, '0' * 40))
        self.assertEqual(sum(1 for key in hosted.RETIRED if key[:2] == (base, seed)), len(gone))

    def test_only_the_patches_official_covers_retire_on_the_v1_1_3_pair(self):
        from hqlib import hosted

        base = '2973acab88a1580343b65a9811748f0c3e14840f'
        seed = '7c9cee81aa86ecc823d7f1d9a55830ac9f09da27'
        gone = ['79ca204a3f4a663ae1b252b09f2b9e5b53a2e594']
        for patch_sha in gone:
            with self.subTest(patch=patch_sha):
                self.assertTrue(hosted.retired(base, seed, patch_sha))
                for args in [('0' * 40, seed, patch_sha), (base, '0' * 40, patch_sha),
                             ('d8778557d325ba4ad5c7da02ec9717c7e7b72e66', seed, patch_sha)]:
                    self.assertFalse(hosted.retired(*args))
        self.assertFalse(hosted.retired(base, seed, '0' * 40))
        self.assertEqual(sum(1 for key in hosted.RETIRED if key[:2] == (base, seed)), len(gone))

    def test_hosted_repair_requires_both_exact_trees_and_preserves_source(self):
        from hqlib import hosted

        self.seed()
        entry = self.queue()[1][1]
        g = queue_git(self.cfg)
        g('checkout', '--detach', 'v0.1.0')
        self.write(g.cwd, 'app.py', 'ONE\nupstream\nthree\n')
        base = self.commit(g.cwd, 'next official')
        self.assertFalse(g.ok('cherry-pick', entry.sha))
        g('checkout', '--conflict=merge', '--', 'app.py'); g('add', 'app.py')
        pre = g('write-tree')
        self.write(g.cwd, 'app.py', 'ONE\nupstream B\nthree\n')
        g('add', 'app.py'); post = g('write-tree')
        folder = Path(self.tmp.name) / 'ci' / 'replay' / base
        folder.mkdir(parents=True)
        (folder / (entry.sha + '.diff')).write_text(g('diff', '-U0', pre, post) + '\n')
        with patch.object(hosted, '__file__', str(Path(self.tmp.name) / 'hqlib' / 'hosted.py')):
            for expected, error in [([post, post], 'preimage changed'), ([pre, pre], 'resolution tree mismatch'),
                                    ([pre, post], None)]:
                g('reset', '--hard', base)
                (folder / 'trees.json').write_text(json.dumps({entry.sha: expected}))
                if error:
                    with self.assertRaisesRegex(Stop, error):
                        hosted.replay_pick(g, self.cfg, base, entry)
                else:
                    self.assertEqual(hosted.replay_pick(g, self.cfg, base, entry), 'ok')
        self.assertEqual(g('rev-parse', 'HEAD^{tree}'), post)
        self.assertEqual(g('show', '-s', '--format=%B', 'HEAD'), g('show', '-s', '--format=%B', entry.sha))
        with patch.object(hosted, '__file__', str(Path(self.tmp.name) / 'hqlib' / 'hosted.py')):
            # A narrowed patch may be reworded, never renamed or given another source or test claim.
            seed = g('show', '-s', '--format=%B', entry.sha)
            for text, error in [(seed.replace(entry.subject, 'fix: what is left of b'), None),
                                (seed.replace('Fork-Patch: b', 'Fork-Patch: other'), 'changes the patch identity')]:
                g('reset', '--hard', base)
                (folder / (entry.sha + '.message')).write_text(text)
                if error:
                    with self.assertRaisesRegex(Stop, error):
                        hosted.replay_pick(g, self.cfg, base, entry)
                else:
                    self.assertEqual(hosted.replay_pick(g, self.cfg, base, entry), 'ok')
                    said = q.patches(g, base, 'HEAD')[0]
                    self.assertEqual((said.subject, said.slug, said.sources, g('rev-parse', 'HEAD^{tree}')),
                                     ('fix: what is left of b', 'b', entry.sources, post))

    def release2(self, files):
        for path, text in files.items():
            self.write(self.up, path, text)
        self.commit(self.up, "release 2")
        sh(self.up, "git", "tag", "-a", "v0.2.0", "-m", "v0.2.0")

    def seed(self):
        self.start()
        self.port("a", {"a.txt": "a\n", "tests/test_a.py": "x = 1\n"})
        self.port("b", {"app.py": "one\nB\nthree\n", "tests/test_b.py": "x = 1\n"})
        self.port("c", {"c.txt": "c\n", "tests/test_c.py": "x = 1\n"})
        self.add("port/a", "port/b", "port/c")

    def test_replay_carries_patches_onto_the_new_release(self):
        self.seed()
        self.release2({"new.txt": "upstream\n"})
        ops.sync(self.cfg, None, abort=False)
        base, patches = self.queue()
        self.assertEqual((base, [p.slug for p in patches]), ("v0.2.0", ["a", "b", "c"]))
        self.assertTrue((self.cfg.worktree / "new.txt").exists())
        self.assertEqual(base_of(self.clone, ops.PREV), "v0.1.0")
        ops.sync(self.cfg, None, abort=False)   # nothing to do the second time
        self.assertEqual(self.queue()[0], "v0.2.0")

    def test_a_patch_upstream_took_stops_for_a_decision_and_is_never_dropped_silently(self):
        self.seed()
        self.release2({"a.txt": "a\n", "tests/test_a.py": "x = 1\n"})
        with self.assertRaises(Stop) as stop:
            ops.sync(self.cfg, None, abort=False)
        self.assertEqual(stop.exception.code, EXIT_DECIDE)
        self.assertIn("a is empty", str(stop.exception))
        with self.assertRaises(Stop):           # running it again asks again
            ops.sync(self.cfg, None, abort=False)
        ops.remove(self.cfg, "a", "in official v0.2.0")
        ops.sync(self.cfg, None, abort=False)
        self.assertEqual([p.slug for p in self.queue()[1]], ["b", "c"])

    def test_a_conflicting_patch_can_be_resolved_or_the_replay_aborted(self):
        self.seed()
        self.release2({"app.py": "ONE\nupstream\nthree\n"})
        with self.assertRaises(Stop) as stop:
            ops.sync(self.cfg, None, abort=False)
        self.assertEqual(stop.exception.code, EXIT_CONFLICT)
        ops.sync(self.cfg, None, abort=True)
        self.assertEqual((self.queue()[0], [p.slug for p in self.queue()[1]]), ("v0.1.0", ["a", "b", "c"]))
        with self.assertRaises(Stop):
            ops.sync(self.cfg, None, abort=False)
        self.write(self.cfg.worktree, "app.py", "ONE\nupstream B\nthree\n")
        queue_git(self.cfg)("add", "app.py")
        ops.sync(self.cfg, None, abort=False)
        base, patches = self.queue()
        self.assertEqual((base, [p.slug for p in patches]), ("v0.2.0", ["a", "b", "c"]))
        self.assertEqual(queue_git(self.cfg)("rev-parse", "--abbrev-ref", "HEAD"), QUEUE)


class TestGates(Lab):
    def checks(self):
        git = queue_git(self.cfg)
        base, patches = q.load(git, "HEAD")
        return (q.shape_problems(git, self.cfg, base, "HEAD", patches), q.hygiene_problems(git, self.cfg, patches),
                *q.gate_problems(git, self.cfg, base, "HEAD"))

    def test_clean_queue_passes(self):
        self.start()
        self.add(self.port("a", {"a.txt": "a\n", "tests/test_a.py": "x = 1\n"}), name="a")
        self.assertEqual(self.checks(), ([], [], [], []))

    def test_schema_version_change_and_migration_are_refused_and_watched_paths_noted(self):
        self.start()
        self.add(self.port("bump", {"ver.py": "SCHEMA_VERSION = 4\n", "migrations/004.sql": "x\n", "tests/test_m.py": "x = 1\n"}), name="bump")
        _shape, _hyg, refuse, notes = self.checks()
        self.assertTrue(any("schema changed 3 → 4" in r for r in refuse), refuse)
        self.assertTrue(any("migrations/004.sql" in r for r in refuse), refuse)
        self.assertTrue(any(n.startswith("ver.py") for n in notes), notes)

    def test_contract_may_grow_but_not_change_or_require_more(self):
        self.start()
        grown = json.loads(json.dumps(CONTRACT))
        grown["methods"].append({"name": "chat.extra", "params": []})
        grown["components"]["schemas"]["Msg"]["properties"]["note"] = {}
        self.add(self.port("grow", {"contract.json": json.dumps(grown), "tests/test_g.py": "x = 1\n"}), name="grow")
        _s, _h, refuse, notes = self.checks()
        self.assertEqual(refuse, [])
        self.assertEqual(len(notes), 2)
        broken = json.loads(json.dumps(grown))
        broken["components"]["schemas"]["Msg"]["required"].append("note")
        del broken["methods"][0]
        self.add(self.port("break", {"contract.json": json.dumps(broken), "tests/test_b.py": "x = 1\n"}, base="port/grow"), name="break")
        _s, _h, refuse, _n = self.checks()
        self.assertTrue(any("newly required" in r for r in refuse), refuse)
        self.assertTrue(any("chat.send" in r and "removed" in r for r in refuse), refuse)

    def test_personal_strings_and_ai_attribution_are_caught_in_any_commit(self):
        self.start()
        leak = self.port("leak", {"a.txt": "log at /home/secret/x\n", "tests/test_a.py": "x = 1\n"},
                         message="fix: leak\n\nCo-authored-by: Robot <r@example.org>\n")
        self.add(leak, name="leak")
        _s, hygiene, _r, _n = self.checks()
        self.assertTrue(any("added lines" in h for h in hygiene), hygiene)
        self.assertTrue(any("commit message" in h for h in hygiene), hygiene)

    def test_notes_list_patches_and_changes_since_the_previous_build(self):
        self.start()
        self.add(self.port("a", {"a.txt": "a\n", "tests/test_a.py": "x = 1\n"},
                           message="fix: a\n\nSource: https://github.com/up/hermes/pull/7\nSource-Head: f00\n"), name="a")
        git = queue_git(self.cfg)
        base, patches = q.load(git, "HEAD")
        old = [q.Patch("0" * 40, "fix: gone", "", "", "", slug="gone", sources=["x:y 1"])]
        ops.record_removed(self.cfg, "gone", "official has it", "0" * 40)
        text = publish.notes(self.cfg, git, base, patches, 2, old)
        self.assertIn("[#7](https://github.com/up/hermes/pull/7)", text)
        self.assertIn("Added: fix: a", text)
        self.assertIn("Removed: fix: gone (official has it)", text)
        self.assertEqual(publish.build_tags(["v0.0.10", "v0.0.2", "v0.1.0", "v0.0.x"]), ["v0.0.2", "v0.0.10"])


class TestLanding(Lab):
    def test_official_readme_is_kept_whole_below_the_fork_section_with_links_made_absolute(self):
        self.write(self.up, "README.md", '<img src="assets/b.png"> [guide](docs/g.md) [x](https://e.org) [top](#a)\n')
        self.commit(self.up, "readme")
        sh(self.up, "git", "tag", "-a", "v0.1.1", "-m", "v0.1.1")
        git = self.start()
        text = publish.landing_readme(self.cfg, git, "v0.1.1")
        intro = (publish.ROOT / "README.fork.md").read_text().rstrip()
        self.assertTrue(text.startswith(intro))
        self.assertIn('src="https://raw.githubusercontent.com/up/hermes/v0.1.1/assets/b.png"', text)
        self.assertIn("[guide](https://github.com/up/hermes/blob/v0.1.1/docs/g.md)", text)
        self.assertIn("[x](https://e.org) [top](#a)", text)


class TestEvidence(unittest.TestCase):
    green = '=== Summary: 10 files, 22 tests passed, 0 failed (100% complete) in 4.0s (2 workers) ===\nHQ_COMPLETED 10\n'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.cfg = Mock(spec=Config)
        self.run_suite = Mock(return_value=(0, self.green))

    def cache(self, inputs='one', env: str | None | Callable = 'stable', fresh=False, kind='python'):
        fingerprint = env if callable(env) else lambda: env
        return evidence.cached(self.directory, inputs, kind, fresh, fingerprint, self.run_suite)[2]

    def test_live_tool_inventory_not_just_the_image_or_lockfile(self):
        import runpy
        scan = runpy.run_path(str(lab.ROOT / 'lab/fingerprint.py'))['scan']
        def signature():
            rows = []
            scan(lambda *parts: rows.append(parts), self.directory)
            return evidence.digest(rows)
        library = self.directory / 'installed.py'
        library.write_text('v1')
        initial = signature()
        pycache = self.directory / '__pycache__'
        pycache.mkdir(); (pycache / 'compiled.pyc').touch()
        self.assertEqual(signature(), initial)
        library.write_text('new version')
        self.assertNotEqual(signature(), initial)
        installed = signature(); library.unlink()
        self.assertNotEqual(signature(), installed)

    def test_vitest_reducer_preserves_failed_file_and_rejects_empty_success(self):
        report = self.directory / 'report.json'
        rows = [{'status': 'passed', 'name': 'a'}, {'status': 'failed', 'name': 'b',
                 'assertionResults': [{'status': 'failed'}]}]
        report.write_text(json.dumps({'success': False, 'testResults': rows}))
        def reduce_report():
            return subprocess.run([sys.executable, '-I', '-c', lab.JS_REPORT, report], text=True, capture_output=True)
        proc = reduce_report()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(evidence.js_failures(1, proc.stdout), {'b': 'assert'})
        report.write_text(json.dumps({'success': True, 'testResults': rows[:1], 'numPassedTests': 0}))
        self.assertNotEqual(reduce_report().returncode, 0)

    def test_exact_key_only_and_forced_refresh(self):
        self.assertFalse(self.cache()); self.assertTrue(self.cache())
        self.assertFalse(self.cache(inputs='changed commit or command'))
        self.assertFalse(self.cache(env='changed toolchain'))
        self.assertFalse(self.cache(fresh=True)); self.assertTrue(self.cache())
        self.assertEqual(self.run_suite.call_count, 4)

    def test_drift_no_fingerprint_and_bad_records_do_not_hit(self):
        self.assertFalse(self.cache(env=Mock(side_effect=['old', 'new'])))
        self.assertFalse(self.cache(env=None)); self.assertFalse(list(self.directory.iterdir()))
        self.cache(); entry, = self.directory.glob('*.json')
        for damaged in ('{}', '[', '[0,"pass","not a checksum"]'):
            entry.write_text(damaged)
            self.assertFalse(self.cache()); self.assertTrue(self.cache())

    def test_bad_refresh_invalidates_old_result_including_on_interrupt(self):
        self.cache(); self.run_suite.return_value = (124, self.green)
        self.assertFalse(self.cache(fresh=True)); self.assertFalse(self.cache())
        self.run_suite.return_value = (0, self.green); self.cache()
        self.run_suite.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.cache(fresh=True)
        self.assertFalse(list(self.directory.glob('*.json')))

    def test_complete_table_not_a_tail_or_partial_error(self):
        summary = self.green.split('HQ_COMPLETED')[0].replace('10 files', '402 files').replace('0 failed', '401 failed; FAILED: 401 of 402 files')
        table = ('=== 400 files with test failures ===\n' + ''.join(f'  tests/test_{i}.py  (1 test failed)\n' for i in range(400))
                 + '=== 1 file that FAILED AT IMPORT/COLLECTION (0 tests ran) ===\n  tests/test_last.py  ImportError\n')
        progress = '[100.0% |   22/~22 | ✓22 | ✗0] ✓ tests/sample.py (1✓, 0.1s)\n' * 402
        raw = (progress + summary + '=== Failure output ===\n--- tests/test_0.py ---\n=== 1 file with test failures ===\n'
               '  bogus.py\n--- tests/test_last.py ---\ntraceback\n' + table)
        # C locale also exercises byte-oriented awk (as in the Debian slot).
        report = subprocess.run(['env', 'LC_ALL=C', 'bash', '-c', lab.PY_REPORT], input=raw, text=True,
                                capture_output=True, check=True).stdout
        failures = evidence.failures(1, report, suite=True)
        self.assertEqual((len(failures), failures['tests/test_last.py']), (401, 'collect'))
        self.assertNotIn('bogus.py', failures)
        self.run_suite.return_value = (1, report)
        self.assertFalse(self.cache()); self.assertTrue(self.cache())
        for rc, text in ((124, report), (0, report), (1, self.green), (1, table), (1, summary + table[:-45]),
                         (1, report.replace('HQ_COMPLETED 402', 'HQ_COMPLETED 401')),
                         (1, report.replace('test_0.py', 'test_1.py')), (0, self.green.replace('22 tests', '0 tests'))):
            with self.subTest(rc=rc), self.assertRaises(ValueError):
                evidence.failures(rc, text, suite=True)

    def test_vitest_needs_current_complete_report_and_never_caches_a_failed_root(self):
        for rc, text in ((0, '{}'), (0, 'null'), (1, '[1,true,{}]'), (0, '[0,true,{}]'), (255, '[1,false,{"x":"assert"}]')):
            with self.assertRaises((ValueError, TypeError)):
                evidence.js_failures(rc, text)
        self.run_suite.return_value = (1, '[1,false,{"x":"assert"}]')
        self.assertFalse(self.cache(kind='vitest')); self.assertFalse(self.cache(kind='vitest'))
        self.run_suite.return_value = (0, '[1,true,{}]')
        self.assertFalse(self.cache(kind='vitest')); self.assertTrue(self.cache(kind='vitest'))

    def test_warm_baseline_cannot_permanently_waive_a_flake(self):
        result = ({'shared.py': 'assert'}, Mock(stderr=evidence.HIT))
        with (patch.object(lab, 'python_result', return_value=result) as suites,
              patch.object(lab, 'py_run', side_effect=[({}, ''), ({}, ''), ({'shared.py': 'assert'}, '')]) as check,
              patch.object(lab, 'js_run') as js, self.assertRaises(Stop) as err):
            lab._full(self.cfg, 'base', 'tip', fresh=False)
        self.assertIn('shared.py', str(err.exception)); self.assertEqual(suites.call_count, 2)
        self.assertEqual([c.args[1:] for c in check.call_args_list],
                         [('base', ['shared.py']), ('tip', ['shared.py']), ('tip', ['shared.py'])])
        js.assert_not_called()

    def test_two_clean_retries_and_all_three_js_roots(self):
        with (patch.object(lab, 'python_result', side_effect=[({'flake.py':'assert'}, Mock(stderr='')), ({}, Mock(stderr=''))]),
              patch.object(lab, 'py_run', return_value=({}, '')) as isolated, patch.object(lab, 'js_run', return_value=({},'')) as js):
            lab._full(self.cfg, 'base', 'tip', fresh=True)
        self.assertEqual(isolated.call_count, 2)
        self.assertEqual([c.args[2] for c in js.call_args_list], ['apps/desktop','ui-tui','web'])
        self.assertTrue(all(c.kwargs == {'suite':True, 'fresh':True} for c in js.call_args_list))

    def test_unrelated_red_js_file_does_not_waive_a_regression(self):
        with (patch.object(lab, 'python_result', return_value=({},Mock(stderr=''))) as py,
              patch.object(lab, 'js_run', side_effect=[({'new':'assert'},''), ({'other':'assert'},'')]),
              self.assertRaisesRegex(Stop, 'new')):
            lab._full(self.cfg, 'base', 'tip', fresh=False)
        py.assert_called_once_with(self.cfg, 'tip', [], suite=True, fresh=False)

    def test_published_rehearsal_keeps_two_lanes_and_joins_every_child(self):
        script = r"""set -eu
source "$1"; LOG_DIR=$2; LOG=$2/report; RUN_ID=r; SCENARIOS=(); CONTAINERS=()
wanted() { return 0; }; say() { :; }
run_scenario() {
  case $1 in
    long) for ((i=0;i<150;i++)); do [[ ! -e $LOG_DIR/third ]] || break; sleep .02; done;
          [[ -e $LOG_DIR/third ]] || return 1;;
    short) sleep .1; touch "$LOG_DIR/short";;
    third) [[ -e $LOG_DIR/short ]] || exit 1; touch "$LOG_DIR/third";;
  esac
  printf '%s\n' "$1" > "$LOG_DIR/$RUN_ID.$1.part"
}
together long short third
[[ ${#SCENARIOS[@]} == 3 && -e $LOG_DIR/third ]]
"""
        subprocess.run(['bash', '-c', script, 'test', lab.ROOT/'rehearse/lanes.sh', self.directory], check=True, timeout=6)
        content = (self.directory/'report').read_text()
        self.assertEqual(content.count('=================== scenario '), 3)


class TestHosted(unittest.TestCase):
    def test_synthetic_git_advertisement_has_exact_content_length(self):
        import io
        import os
        from rehearse import fakegh
        with tempfile.TemporaryDirectory() as d, patch.object(fakegh, 'STATE_DIR', Path(d)):
            sh(d, 'git', 'init', '--bare', '-b', 'tools', 'tiny.git')
            handler = Mock(command='GET', wfile=io.BytesIO())
            env = dict(PATH=os.environ['PATH'], HOME=d, GIT_PROJECT_ROOT=d, GIT_HTTP_EXPORT_ALL='1',
                       PATH_INFO='/tiny.git/info/refs', QUERY_STRING='service=git-upload-pack', REQUEST_METHOD='GET')
            fakegh.Handler._hosted_git(handler, env, b'', 'tiny')
            reply = handler.wfile.getvalue()
            self.assertIn(b'git-upload-pack', reply)
            handler.send_response.assert_called_once_with(200)
            handler.send_header.assert_any_call('Content-Length', str(len(reply)))

    def test_missing_skipped_cancelled_or_duplicate_job_cannot_pass(self):
        from hqlib.hosted import require_jobs
        names = ['prepare', *[f'tests ({n})' for n in [*range(1,13), 'apps/desktop','ui-tui','web','patch']],
                 *[f'rehearsals ({s})' for s in ('fork-then-official,official-base','lc-c-cli','no-record','official-to-fork')]]
        jobs = [dict(name=n, conclusion='success') for n in names]
        require_jobs(jobs)
        for invalid in [jobs[:-1], jobs+jobs[:1], *[jobs[:-1]+[dict(name=names[-1],conclusion=c)]
                        for c in ('skipped','cancelled','failure',None)]]:
            with self.assertRaises(ValueError):
                require_jobs(invalid)

    def test_exact_union_checks_actual_paths_and_candidate(self):
        from hqlib.hosted import verify_union
        files = [f'tests/test_{i}.py' for i in range(12)]
        reports = [dict(slice=i+1, tip='candidate', files=[p]) for i,p in enumerate(files)]
        verify_union('candidate', files, reports)
        for invalid in [reports[:-1], reports[:-1]+reports[:1],
                        [*reports[:-1], {**reports[-1], 'tip':'stale'}],
                        [*reports[:-1], {**reports[-1], 'files':files[:1]}]]:
            with self.assertRaises(ValueError):
                verify_union('candidate', files, invalid)


class TestReleaseEvidence(Lab):
    def test_resume_hosted_release_never_uses_local_receipt_or_rehearsal(self):
        git = self.start()
        self.add(self.port("patch", {"test_a.py": "def test_a(): pass\n"}), name="patch")
        tag, base, tip = 'v0.0.3', 'v0.1.0', git('rev-parse', 'HEAD')
        self.cfg.dist, self.cfg.upstream = 'Zeus-Deus/hermes-fork', 'NousResearch/hermes-agent'
        state = {'stage': 'prerelease', 'tag': tag, 'tip': tip, 'hosted_verdict': {'run_id': 123}}
        publish.state_file(self.cfg).write_text(json.dumps(state))
        with patch.object(publish.hosted_verdict, 'verify_verdict', return_value={'base_tag': base}) as verify, \
             patch.object(publish.hosted_rehearsal, 'controller'), \
             patch.object(publish.hosted_rehearsal, 'dispatch', return_value={'id': 42}) as dispatch, \
             patch.object(publish.hosted_rehearsal, 'wait', side_effect=Stop('red drill')), \
             patch.object(publish, 'rehearse', side_effect=AssertionError), \
             patch.object(lab, 'tested_file', side_effect=AssertionError), \
             patch.object(publish, 'gh', side_effect=AssertionError):
            with self.assertRaisesRegex(Stop, 'cannot change the gate'):
                publish.release(self.cfg, git, ci_run='124')
            with self.assertRaisesRegex(Stop, 'red drill'):
                publish.release(self.cfg, git)
            verify.assert_called_once_with('123', tip, git('rev-parse', base+'^{commit}'))
            self.assertEqual(dispatch.call_args.args[1], 'candidate')
            self.assertEqual(json.loads(publish.state_file(self.cfg).read_text())['stage'], 'prerelease')

    def test_quick_legacy_and_failed_refresh_cannot_release(self):
        git = self.start()
        self.add(self.port('patch', {'app.py': 'new\n', 'tests/test_app.py': 'test\n'}), name='patch')
        tip = git('rev-parse', 'HEAD')
        receipt = lab.tested_file(self.cfg)
        for legacy in ({'tip': tip}, {'tip': tip, 'full': True}):
            receipt.write_text(json.dumps(legacy))
            with self.assertRaisesRegex(Stop, 'completed release gate'):
                publish.release(self.cfg, git)
        with patch.object(lab, 'run_all', side_effect=[({},''), ({'tests/test_app.py':'assert'},'')]*3):
            with patch.object(lab, '_full') as suites:
                lab.test(self.cfg, git, full=False, quick=True)
                self.assertFalse(receipt.exists()); suites.assert_not_called()
                lab.test(self.cfg, git, full=False)
                base_sha = git('rev-parse','v0.1.0^{commit}')
                suites.assert_called_once_with(self.cfg, base_sha, tip, fresh=False)
                record = json.loads(receipt.read_text())
                self.assertEqual(record['base_sha'], base_sha)
                with patch.object(publish, 'preflight', side_effect=Stop('at preflight')), self.assertRaisesRegex(Stop, 'at preflight'):
                    publish.release(self.cfg, git)
                for field in ('gate', 'base_sha', 'tip', 'full'):
                    receipt.write_text(json.dumps({**record, field: None}))
                    with self.assertRaisesRegex(Stop, 'completed release gate'):
                        publish.release(self.cfg, git)
                receipt.write_text(json.dumps(record))
                suites.side_effect = Stop('failed')
                with self.assertRaisesRegex(Stop, 'failed'):
                    lab.test(self.cfg, git, full=True)
                self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
