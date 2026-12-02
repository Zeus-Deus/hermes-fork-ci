"""One-off hosted observations. No diagnostic is gate evidence; never export raw homes or logs."""
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile


def fifo():
    path = 'tests/gateway/test_journey_compress_restart_fifo.py'
    # The observer only records synthetic events already witnessed by the test. No change to its inputs or assertions.
    src = Path(path); text = src.read_text()
    # Keep a size-only trace outside the checkout: the restart truncates the daemon's first log.
    engine = Path('agent/turn_context_compaction.py')
    mark = '    # getattr guard: compressor doubles and plugin engines lack this method'
    code = engine.read_text(); assert code.count(mark) == 1
    code = code.replace(mark, '''    with open(__import__('os').path.join(__import__('os').environ['HERMES_HOME'], 'shadow-metrics'), 'a') as trace:
        print(len(out.messages), _preflight_tokens, _compressor.threshold_tokens, _compressor.tail_token_budget, len(out.active_system_prompt or ''), len(agent.tools or []), len(str(agent.tools or [])), file=trace)
''' + mark)
    engine.write_text(code)
    marker = '        peer.release.set()\n        peer.shutdown()'
    assert text.count(marker) == 1
    text = text.replace(marker, '''        print('FIFO witness', [(m, sum(r['model'] == m for r in peer.requests)) for m in ('original','summary')], peer.blocked.is_set())
        for req in peer.requests:
            msgs=json.loads(req['wire']); marker=req['text'].split(' ',1)[0]
            print('FIFO envelope', req['model'] in ('original','summary'), marker if marker in (*FOLLOWERS, *(f'PRESSURE_{i}' for i in range(12))) else 'other', len(req['wire']), len(str(msgs[0]['content'])), 'SUMMARY_RETAINED_FACTS' in req['wire'], [i for i in range(12) if any(str(m.get('content','')).startswith(f'PRESSURE_{i} ') for m in msgs)], [k for k in ('AGENTS.md','Available Skills','Runtime Environment','Hermes Agent - Development Guide','User profile') if k.lower() in str(msgs[0]['content']).lower()])
        log = (home / 'restart.log').read_text(errors='replace') if (home / 'restart.log').exists() else ''
        for line in (home / 'shadow-metrics').read_text().splitlines() if (home / 'shadow-metrics').exists() else []:
            if __import__('re').fullmatch(r'[0-9 ]+', line): print('FIFO metrics', line)
        for category in ('ModuleNotFoundError', 'ImportError', 'FileNotFoundError', 'PermissionError', 'TimeoutError', 'AF_UNIX path too long', 'context_length_exceeded', 'RuntimeError', 'TypeError', 'ValueError', 'APIConnectionError', 'AuthenticationError', 'No usable', 'no credentials', 'compression'):
            if category.lower() in log.lower(): print('FIFO category',category)
        for frame in __import__('re').findall(r'File "[^"\\n]*/([a-z_]+\\.py)", line ([0-9]+)', log)[-10:]: print('FIFO frame', *frame)
''' + marker)
    src.write_text(text)
    proc = sp.run(['scripts/run_tests.sh', path, '-q', '-s', '--tb=long'], stdout=sp.PIPE, stderr=sp.STDOUT, text=True, errors='replace', env={**os.environ,'HERMES_TEST_FILE_RETRIES':'0','HERMES_TEST_FORKSERVER':'1'})
    for line in proc.stdout.splitlines():
        if line.startswith(('FIFO witness [','FIFO category ','FIFO frame ','FIFO envelope ','FIFO metrics ')): print(line[:200])
    print('Journey lines:', sorted(set(re.findall(r'test_journey_compress_restart_fifo\.py:(\d+)',proc.stdout))))
    print('Error types:',sorted(set(re.findall(r'^E\s+(?:[a-z_.]+\.)?([A-Za-z]+Error)\b',proc.stdout,re.M))))
    return proc.returncode


def desktop():
    # Same fixture on both sides; do not dismiss overlays or force clicks. Only sample structure, not text or URLs.
    root = Path('apps/desktop')
    spec = root / 'e2e/shadow-composer.spec.ts'
    spec.write_text('''import { test, expect } from './test'
import { setupMockBackend, waitForAppReady } from './fixtures'
test('inspect the composer', async () => {
  test.setTimeout(150000)
  const f = await setupMockBackend()
  try { await waitForAppReady(f, 60000) }
  finally {
    console.log('COMPOSER', await f.page.evaluate(() => {
      const el = document.querySelector('[data-slot="composer-root"] [contenteditable="true"]'); if (!el) return 'absent';
      const b = el.getBoundingClientRect(); let hit = document.elementFromPoint(b.x+b.width/2,b.y+b.height/2);
      const route = []; while (hit && route.length<12) { route.push([hit.tagName,hit.getAttribute('data-slot'),hit.getAttribute('role')]); hit=hit.parentElement }
      const labels=['Set up Hermes Desktop','Connect to existing Hermes','Getting started','Welcome','Connect','Skip tour','New version','No provider','Update available','Start tour','Trust this','Choose your','Get started','Skip for now'];
      return JSON.stringify([b.toJSON(),[innerWidth,innerHeight],route,labels.filter(x=>document.body.innerText.toLowerCase().includes(x.toLowerCase()))])
    })); await f.cleanup()
  }
})''')
    proc = sp.run(['xvfb-run','-a','--server-args=-screen 0 1280x1024x24','pnpm','exec','playwright','test','--workers=1','--retries=0','--reporter=list', 'e2e/shadow-composer.spec.ts'], cwd=root, stdout=sp.PIPE, stderr=sp.STDOUT,text=True,errors='replace')
    for line in proc.stdout.splitlines():
        if 'COMPOSER ' in line and len(line)<1600: print(line[line.index('COMPOSER '):])
    return proc.returncode


if __name__ == '__main__':
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    sys.exit({'fifo':fifo,'desktop':desktop}[sys.argv[1]]())
