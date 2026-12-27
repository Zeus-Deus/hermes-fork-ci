"""The live drill runs an updater step again only when GitHub could not be reached."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

INSIDE = Path(__file__).resolve().parent.parent / 'rehearse' / 'inside.sh'
STOPPED = '✗ Could not resolve the stable source channel: '
REFUSED = STOPPED + 'Connection to api.github.com failed ([Errno 111] Connection refused) — check your connection.'


def step(*answers):
    """(exit status, tries, notes) of a step whose nth try prints and returns answers[n]; the last one repeats."""
    text = INSIDE.read_text()
    helpers = text[text.index('github_unreachable() {'):text.index('# ---- installs ----')]
    with TemporaryDirectory() as tmp:
        for n, (code, line) in enumerate(answers, 1):
            (Path(tmp) / f'{n}').write_text(f'{line}\n')
            (Path(tmp) / f'{n}.rc').write_text(str(code))
        script = helpers + """
network_facts() { echo facts; }
sleep() { :; }
check() { printf '%s\n' "$1" >> "$D/notes"; }
fake() {
  local n; n=$(( $(cat "$D/tries" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$D/tries"
  [ "$n" -le "$LAST" ] || n=$LAST
  cat "$D/$n"; return "$(cat "$D/$n.rc")"
}
updater_step "$D/log" fake; echo "rc=$?"
"""
        out = subprocess.run(['bash', '-uo', 'pipefail', '-c', script], capture_output=True, text=True, timeout=20,
                             env={'PATH': '/usr/bin:/bin', 'D': tmp, 'LAST': str(len(answers))})
        notes = Path(tmp) / 'notes'
        return out.stdout.strip(), int((Path(tmp) / 'tries').read_text()), notes.read_text().split() if notes.exists() else []


class UpdaterStepTest(unittest.TestCase):
    def test_a_refused_connection_is_tried_again_and_noted(self):
        self.assertEqual(step((1, REFUSED), (0, 'updated')), ('rc=0', 2, ['INFO']))

    def test_a_connection_that_stays_refused_still_fails(self):
        self.assertEqual(step((1, REFUSED)), ('rc=1', 4, ['INFO'] * 3))

    def test_any_other_failure_is_final_at_once(self):
        for line in ('✗ Update failed: build error', STOPPED + 'No published stable release',
                     STOPPED + 'Origin tag v0.0.9 does not match the published release commit'):
            with self.subTest(line):
                self.assertEqual(step((1, line), (0, 'updated')), ('rc=1', 1, []))

    def test_a_step_that_works_runs_once(self):
        self.assertEqual(step((0, 'updated')), ('rc=0', 1, []))


if __name__ == '__main__':
    unittest.main()
