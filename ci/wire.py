"""Replay a small fixed stock-client transcript in a disposable hosted checkout."""
import json
import os
from pathlib import Path
import queue
import re
import subprocess as sp
import tempfile
import threading


REQUESTS = [('session.list', {'title': 'Bot Chat', 'include_hidden': True}),
            ('config.get', {'key': 'project', 'cwd': '.'}),
            ('config.get', {'key': 'service_tier'}),
            ('config.get', {'key': 'shadow_unknown_key'})]


def capture(home):
    env = {k: v for k, v in os.environ.items() if k in ('LANG', 'PATH', 'VIRTUAL_ENV')}
    env.update(HOME=str(home), HERMES_HOME=str(home/'.hermes'), PYTHONUNBUFFERED='1')
    proc = sp.Popen([os.environ['HERMES_PYTHON'], '-m', 'tui_gateway.entry'], env=env,
                    stdin=sp.PIPE, stdout=sp.PIPE, text=True, start_new_session=True)
    frames = []
    lines = queue.Queue()
    reader, writer = proc.stdout, proc.stdin
    assert reader is not None and writer is not None
    def drain():
        for line in reader:
            lines.put(line)
        lines.put(None)
    threading.Thread(target=drain, daemon=True).start()
    def read():
        line = lines.get(timeout=60)
        if line is None:
            raise ValueError('gateway closed before replying')
        frame = json.loads(line)
        if frame.get('jsonrpc') != '2.0':
            raise ValueError('invalid JSON-RPC frame')
        frames.append(frame)
        return frame
    try:
        ready = read()['params']
        if ready['type'] != 'gateway.ready' or not re.fullmatch('[a-f0-9]{32}', ready['payload']['replay_epoch']):
            raise ValueError('missing ready event or replay epoch')
        # Upstream event_replay.py generates a fresh UUID on every process start.
        ready['payload']['replay_epoch'] = '<process epoch>'
        for i, (method, params) in enumerate(REQUESTS, 1):
            if params.get('key') == 'project':
                # The client asks about its project, not the changing application checkout.
                project = home/'project'; project.mkdir()
                params = {**params, 'cwd': str(project)}
            writer.write(json.dumps(dict(jsonrpc='2.0', id=i, method=method, params=params))+'\n')
            writer.flush()
            while True:
                frame = read()
                if 'id' not in frame:
                    continue
                if frame['id'] != i or ('result' in frame) == ('error' in frame):
                    raise ValueError('invalid response')
                if i == 1 and 'result' not in frame or i == len(REQUESTS) and 'error' not in frame:
                    raise ValueError('missing session list or error control')
                break
        return frames
    finally:
        writer.close()
        try:
            proc.wait(timeout=5)
        except sp.TimeoutExpired:
            proc.kill(); proc.wait()


def main():
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise SystemExit('hosted only')
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)/'client'
        def at(rev):
            sp.run(['git', 'checkout', '--quiet', '--detach', rev], check=True)
            if sp.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() != rev:
                raise ValueError('wrong wire fixture')
            with tempfile.TemporaryDirectory(dir=d) as empty:
                Path(empty).rename(home)
                try:
                    return capture(home)
                finally:
                    home.rename(empty)
        bare = at(os.environ['BASE']); candidate = at(os.environ['TIP'])
        if bare != candidate:
            # Only synthetic inputs are used. Log differing field paths, not payloads.
            def differences(a, b, path):
                if type(a) is type(b) and isinstance(a, (dict, list)):
                    left = set(a) if isinstance(a, dict) else set(range(len(a)))
                    right = set(b) if isinstance(b, dict) else set(range(len(b)))
                    for k in sorted(left | right):
                        child = f'{path}.{k}'
                        if k not in left or k not in right: yield child
                        else: yield from differences(a[k], b[k], child)
                elif a != b or type(a) is not type(b): yield path
            raise ValueError('stock-client responses/events differ: '+', '.join(differences(bare,candidate,'frame'))[:1500])
        print('Matched stock-client frames:', len(bare))


if __name__ == '__main__':
    main()
