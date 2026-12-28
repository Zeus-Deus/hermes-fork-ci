"""The live drill's containers never ask a resolver that runs on the runner itself."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

RUN = Path(__file__).resolve().parent.parent / 'rehearse' / 'run.sh'


def resolvers(*files):
    """What upstream_resolvers prints for these resolv.conf texts; None is a file that does not exist."""
    text = RUN.read_text()
    helper = text[text.index('upstream_resolvers() {'):text.index('if [ "$STAGE" != lifecycle ]; then\n  for server')]
    with TemporaryDirectory() as tmp:
        paths = [Path(tmp) / str(n) for n in range(len(files))]
        for path, content in zip(paths, files):
            if content is not None:
                path.write_text(content)
        out = subprocess.run(['bash', '-uo', 'pipefail', '-c', helper + 'upstream_resolvers "$@"', 'x', *map(str, paths)],
                             capture_output=True, text=True, timeout=20)
    return out.stdout.split()


class UpstreamResolversTest(unittest.TestCase):
    def test_a_resolver_on_the_runner_is_left_out(self):
        own = 'nameserver 127.0.0.100\nnameserver 127.0.0.53\nnameserver 168.63.129.16\n'
        self.assertEqual(resolvers('nameserver 168.63.129.16\n', own), ['168.63.129.16'])
        self.assertEqual(resolvers(None, own), ['168.63.129.16'])

    def test_without_an_upstream_resolver_podman_keeps_its_default(self):
        self.assertEqual(resolvers(None, '# nameserver 192.0.2.1\nnameserver 127.0.0.53\nnameserver ::1\n'), [])

    def test_at_most_three_each_once(self):
        many = ''.join(f'nameserver 192.0.2.{n}\n' for n in (1, 1, 2, 3, 4))
        self.assertEqual(resolvers(many, many), ['192.0.2.1', '192.0.2.2', '192.0.2.3'])


if __name__ == '__main__':
    unittest.main()
