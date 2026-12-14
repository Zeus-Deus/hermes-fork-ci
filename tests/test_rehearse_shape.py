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
state = module_from_spec(_spec)
_spec.loader.exec_module(state)

COMMON = ['.hermes/config.yaml', '.hermes/state.db', '.hermes/profiles/<profile>/config.yaml']
CHECK = 'plugin-update-checks/last-run'


def diff(fork_files, official_files):
    """(exit code, output lines) of shapediff for two homes that differ only in their file names."""
    with TemporaryDirectory() as tmp:
        paths = []
        for name, files in (('fork', fork_files), ('official', official_files)):
            path = Path(tmp) / f'{name}.json'
            path.write_text(json.dumps({'files': sorted(files), 'runtime': [], 'sqlite': {}, 'keys': {},
                                        'versions': {}, 'enums': {}, 'unreadable': []}))
            paths.append(str(path))
        out = StringIO()
        with redirect_stdout(out):
            code = state.shapediff(SimpleNamespace(fork=paths[0], official=paths[1]))
    return code, out.getvalue().splitlines()


class ShapeDiffTest(unittest.TestCase):
    def test_a_profile_copy_of_a_file_official_wrote_in_its_default_home_is_not_a_failure(self):
        both = COMMON + ['.hermes/' + CHECK]
        code, lines = diff(both + ['.hermes/profiles/<profile>/' + CHECK], both)
        self.assertEqual(code, 0, lines)
        self.assertEqual([line for line in lines if line.startswith(('FAIL', 'REVIEW'))], [])
        self.assertTrue(any(line.startswith('NOTE: .hermes/profiles/<profile>/' + CHECK) for line in lines), lines)

    def test_a_profile_entry_official_wrote_nowhere_still_fails(self):
        code, lines = diff(COMMON + ['.hermes/profiles/<profile>/' + CHECK], COMMON)
        self.assertEqual(code, 1, lines)
        self.assertTrue(any(line.startswith('FAIL: top-level state entry only the fork writes: '
                                            '.hermes/profiles/<profile>/plugin-update-checks') for line in lines), lines)

    def test_only_the_same_file_counts_not_its_directory(self):
        official = COMMON + ['.hermes/plugin-update-checks/last-run']
        code, lines = diff(official + ['.hermes/profiles/<profile>/plugin-update-checks/other.json'], official)
        self.assertEqual(code, 1, lines)

    def test_a_default_home_entry_only_the_build_wrote_still_fails(self):
        code, lines = diff(COMMON + ['.hermes/' + CHECK], COMMON)
        self.assertEqual(code, 1, lines)
        self.assertTrue(any('.hermes/plugin-update-checks' in line and line.startswith('FAIL') for line in lines), lines)

    def test_equal_homes_have_no_differences(self):
        self.assertEqual(diff(COMMON, COMMON)[0], 0)


if __name__ == '__main__':
    unittest.main()
