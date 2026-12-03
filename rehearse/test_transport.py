"""Offline regression for the shadow Git service. Only synthetic Git objects; no applications."""
import concurrent.futures
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from rehearse import fakegh


class ShadowTransport(unittest.TestCase):
    def test_large_bodies_are_refused_before_reading_payload(self):
        with patch.dict(os.environ, HQ_SIM_HOSTED='1'):
            for headers, prefix in [({'Content-Length': '16777217'}, b''),
                                    ({'Transfer-Encoding': 'chunked'}, b'1000001\r\n')]:
                body = io.BytesIO(prefix + b'payload')
                with self.assertRaises(OverflowError):
                    fakegh.Handler._body(Mock(headers=headers, rfile=body))
                self.assertEqual(body.read(), b'payload')

    def test_partial_clone_of_tag_with_unrelated_default_branch(self):
        here = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(PATH=os.environ['PATH'], HOME=tmp, TMPDIR=tmp, GIT_CONFIG_NOSYSTEM='1',
                       GIT_AUTHOR_NAME='Fixture', GIT_COMMITTER_NAME='Fixture',
                       GIT_AUTHOR_EMAIL='fixture@example.invalid', GIT_COMMITTER_EMAIL='fixture@example.invalid')

            def run(*args, data=None):
                cmd = subprocess.run(args, cwd=root, env=env, input=data, capture_output=True, text=True, timeout=30)
                self.assertEqual(cmd.returncode, 0, cmd.stderr)
                self.assertNotIn('shallow roots', cmd.stderr)
                return cmd.stdout.strip()

            def git(repo, *args, **kw):
                return run('git', '-C', repo, *args, **kw)

            src = root / 'source.git'
            run('git', 'init', '-q', '--bare', '-b', 'tools', src)

            def node(content, *parents):
                blob = git(src, 'hash-object', '-w', '--stdin', data=content)
                tree = git(src, 'mktree', data=f'100644 blob {blob}\tfile\n')
                return git(src, 'commit-tree', tree, *parents, '-m', 'fixture')

            prior = node('earlier'); prev = node('previous', '-p', prior)
            base = node('old', '-p', prior); tip = node('current', '-p', base)
            tools = node('tools', '-p', node('manager history'))
            for tag, sha in [('v1.2.2', prior), ('v1.2.3', base), ('v0.0.1', prev)]:
                git(src, 'tag', '-a', tag, sha, '-m', tag)
            git(src, 'update-ref', 'refs/heads/tools', tools)
            git(src, 'update-ref', 'refs/heads/candidate', tip)
            bundle = root / 'queue.bundle'
            git(src, 'bundle', 'create', bundle, 'refs/heads/candidate', '^' + base)
            git(src, 'update-ref', '-d', 'refs/heads/candidate')
            off = root / 'off.git'; dist = root / 'dist.git'
            env.update(BASE_TAG='v1.2.3', BASE_OBJECT=git(src, 'rev-parse', 'v1.2.3'), BASE=base, TIP=tip)
            run('bash', here / 'shadow-repos.sh', src.as_uri(), src.as_uri(), off, dist, bundle,
                'v0.0.1', git(src, 'rev-parse', 'v0.0.1'), 'v0.0.2')
            self.assertEqual(git(dist, 'for-each-ref', '--format=%(refname)', 'refs/heads'), 'refs/heads/tools')
            self.assertEqual(git(dist, 'rev-parse', 'v1.2.2'), git(src, 'rev-parse', 'v1.2.2'))
            self.assertEqual(git(dist, 'tag', '--merged', prev, '--list', 'v1.*'), 'v1.2.2')
            for repo in [off, dist]:
                self.assertEqual(git(repo, 'rev-parse', '--is-shallow-repository'), 'false')
                git(repo, 'fsck', '--connectivity-only')

            state = root / 'service'
            run('python3', here / 'fakegh.py', 'init', '--state', state, '--repo', f'fixture/dist={dist}')
            cert = root / 'cert'; key = root / 'key'
            run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1', '-out', cert, '-keyout', key)
            with patch.object(fakegh, 'STATE_DIR', state), patch.dict(os.environ, HQ_SIM_HOSTED='1'), \
                    fakegh.Server(('127.0.0.1', 0), fakegh.Handler) as server:
                server.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server.context.load_cert_chain(cert, key)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    env.update(GIT_SSL_CAINFO=str(cert), GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.extraHeader',
                               GIT_CONFIG_VALUE_0='Host: github.com', GIT_TERMINAL_PROMPT='0')
                    url = f'https://127.0.0.1:{server.server_port}/fixture/dist.git'

                    def clone(i):
                        dest = root / f'clone-{i}'
                        run('git', 'clone', '--filter=blob:none', '--branch', 'v0.0.2', url, dest)
                        self.assertEqual(git(dest, 'rev-parse', 'HEAD'), tip)
                        self.assertEqual(git(dest, 'rev-parse', 'origin/tools'), tools)
                        old_blob = git(src, 'rev-parse', 'v1.2.3:file')
                        self.assertIn('?' + old_blob, git(dest, 'rev-list', '--objects', '--all', '--missing=print').splitlines())
                        self.assertEqual(git(dest, 'show', 'v1.2.3:file'), 'old')
                        self.assertEqual((dest / 'file').read_text(), 'current')

                    with concurrent.futures.ThreadPoolExecutor(5) as pool:
                        list(pool.map(clone, range(5)))
                finally:
                    server.shutdown(); thread.join()
            requests = [json.loads(row) for row in (state / 'requests.jsonl').read_text().splitlines()]
            self.assertTrue(any(row['path'].endswith('/git-upload-pack') for row in requests))
            self.assertEqual({row['status'] for row in requests}, {200})


if __name__ == '__main__':
    unittest.main()
