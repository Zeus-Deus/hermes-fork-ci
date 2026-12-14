"""The shape comparison of the live drill: which files only the build wrote count as a failure."""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

_spec = spec_from_file_location('rehearse_state', Path(__file__).resolve().parent.parent / 'rehearse' / 'state.py')
assert _spec is not None and _spec.loader is not None
state = module_from_spec(_spec)
_spec.loader.exec_module(state)

COMMON = ['.hermes/config.yaml', '.hermes/state.db', '.hermes/profiles/<profile>/config.yaml']
DEFAULT = '.hermes/plugin-update-checks/'
PROFILE = '.hermes/profiles/<profile>/plugin-update-checks/'
TICK = [DEFAULT + 'last-run', DEFAULT + 'results.json']


def diff(fork_files, official_files, fork_keys=None, official_keys=None):
    """(exit code, output lines) of shapediff for two captured homes."""
    with TemporaryDirectory() as tmp:
        paths = []
        for name, files, keys in (('fork', fork_files, fork_keys), ('official', official_files, official_keys)):
            path = Path(tmp) / f'{name}.json'
            path.write_text(json.dumps({'files': sorted(files), 'runtime': [], 'sqlite': {}, 'keys': keys or {},
                                        'versions': {}, 'enums': {}, 'unreadable': []}))
            paths.append(str(path))
        out = StringIO()
        with redirect_stdout(out):
            code = state.shapediff(SimpleNamespace(fork=paths[0], official=paths[1]))
    return code, out.getvalue().splitlines()


def marked(lines, *kinds):
    return [line for line in lines if line.startswith(kinds)]


class ShapeDiffTest(unittest.TestCase):
    def test_the_per_home_tick_files_in_a_profile_are_not_a_failure_when_official_wrote_them_by_default(self):
        official = COMMON + TICK
        code, lines = diff(official + [PROFILE + 'last-run', PROFILE + 'results.json'], official)
        self.assertEqual(code, 0, lines)
        self.assertEqual(marked(lines, 'FAIL', 'REVIEW'), [])
        self.assertEqual(len(marked(lines, 'NOTE: ' + PROFILE)), 2, lines)

    def test_they_still_fail_when_official_wrote_them_nowhere(self):
        code, lines = diff(COMMON + [PROFILE + 'last-run'], COMMON)
        self.assertEqual(code, 1, lines)
        self.assertTrue(marked(lines, 'FAIL: top-level state entry only the fork writes: ' + PROFILE.rstrip('/')), lines)

    def test_another_file_in_that_directory_still_fails(self):
        official = COMMON + TICK
        code, lines = diff(official + [PROFILE + 'other.json'], official)
        self.assertEqual(code, 1, lines)

    def test_another_profile_file_official_wrote_only_by_default_still_fails(self):
        official = COMMON + ['.hermes/gateway-starts.log']
        code, lines = diff(official + ['.hermes/profiles/<profile>/gateway-starts.log'], official)
        self.assertEqual(code, 1, lines)

    def test_a_tick_file_with_a_key_official_did_not_write_still_fails(self):
        official = COMMON + TICK
        code, lines = diff(official + [PROFILE + 'results.json'], official,
                           fork_keys={PROFILE + 'results.json': ['[].name', '[].applied_at']},
                           official_keys={DEFAULT + 'results.json': ['[].name']})
        self.assertEqual(code, 1, lines)

    def test_a_tick_file_with_the_keys_official_wrote_passes(self):
        official = COMMON + TICK
        code, lines = diff(official + [PROFILE + 'results.json'], official,
                           fork_keys={PROFILE + 'results.json': ['[].name']},
                           official_keys={DEFAULT + 'results.json': ['[].name', '[].latest']})
        self.assertEqual(code, 0, lines)

    def test_a_review_line_stays_a_review_line(self):
        # Official's profile has the marker but not the results: the extra file was a REVIEW before and is now.
        official = COMMON + TICK + [PROFILE + 'last-run']
        code, lines = diff(official + [PROFILE + 'results.json'], official)
        self.assertEqual(code, 3, lines)
        self.assertEqual(marked(lines, 'REVIEW'), ['REVIEW: fork also creates ' + PROFILE + 'results.json'])

    def test_a_default_home_entry_only_the_build_wrote_still_fails(self):
        code, lines = diff(COMMON + TICK, COMMON)
        self.assertEqual(code, 1, lines)
        self.assertEqual(len(marked(lines, 'FAIL')), 2, lines)

    def test_equal_homes_have_no_differences(self):
        self.assertEqual(diff(COMMON, COMMON)[0], 0)


if __name__ == '__main__':
    unittest.main()
