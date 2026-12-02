"""Hosted diagnostics for the actual multi-profile journeys, never gate evidence."""
from pathlib import Path
import os
import re
import subprocess as sp
import sys

assert os.environ.get('GITHUB_ACTIONS') == 'true'
spec = sys.argv[1]
assert spec in ('theme-scope', 'fleet-rail-remote-primary')
file = f'apps/desktop/e2e/{spec}.spec.ts'
if not Path(file).exists():
    Path(file).write_bytes(sp.check_output(['git', 'show', '7f7b9b6073cb7ecbe0f3f611c441698ebd39f54e:' + file]))
source = Path(file).read_text()
for home, url in [('sandbox.hermesHome','mock.url'), ('dir' if spec == 'theme-scope' else 'home','mockUrl')]:
    old = f'writeEnvFile({home})'
    assert source.count(old) == 1
    source = source.replace(old, f'writeEnvFile({home}, undefined, {url})')
Path(file).write_text(source)
helper = Path('tests-js/scripts/desktop-chat-smoke.ts')
text = helper.read_text()
mark = '    throw new Error(`${(error as Error).message} -- composer not interactable `'
assert text.count(mark) == 1
helper.write_text(text.replace(mark, '''    console.log('SHADOW HIT', await page.evaluate(() => {
      const el = document.querySelector('[data-slot="composer-root"] [contenteditable="true"]'); if (!el) return 'absent';
      const b = el.getBoundingClientRect(); let hit = document.elementFromPoint(b.x+b.width/2,b.y+b.height/2);
      const route = []; while (hit && route.length<12) { route.push([hit.tagName,hit.getAttribute('data-slot'),hit.getAttribute('role'),[...hit.classList].filter(x=>x.startsWith('z-')||x==='fixed')]); hit=hit.parentElement }
      const labels=['No usable credentials','Set up Hermes','Connect to existing','Getting started','Welcome','Connect','Skip tour','No provider','Update available','Start tour','Trust this','Choose your','Get started','Skip for now','Choose a profile','Select profile','Gateway','Open settings','Something went wrong','inference unavailable','Offline','ready','default','research'];
      return JSON.stringify([b.toJSON(),[innerWidth,innerHeight],route,labels.filter(x=>document.body.innerText.toLowerCase().includes(x.toLowerCase()))])
    }));
''' + mark))
root = Path('apps/desktop')
result = sp.run(['xvfb-run','-a','--server-args=-screen 0 1280x1024x24','pnpm','exec','playwright','test','--workers=1','--retries=0','--reporter=list',f'e2e/{spec}.spec.ts'], cwd=root, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, errors='replace')
for line in result.stdout.splitlines():
    if 'SHADOW HIT ' in line and len(line)<1600: print(line[line.index('SHADOW HIT '):])
    if re.fullmatch(r'\s*\d+ (?:failed|did not run|passed(?: \([0-9.sm]+\))?)', line): print(line.strip())
print('Categories:', [s for s in ('composer not interactable','No usable credentials','AF_UNIX path too long','remote hermes serve exited early','remote hermes serve never became ready','statusbar','profile-rail','Timeout','ModuleNotFoundError') if s in result.stdout])
sys.exit(result.returncode)
