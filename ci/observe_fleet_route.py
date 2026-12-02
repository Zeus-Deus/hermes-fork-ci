"""One disposable hosted observer; emit only synthetic route IDs and source coordinates."""
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile

assert os.environ.get('GITHUB_ACTIONS') == 'true'
root = Path(__file__).resolve().parents[1]
base = 'a428f5344f777ccafe389c79d5b09384abef1437'
seed = '7f7b9b6073cb7ecbe0f3f611c441698ebd39f54e'
assert sp.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == seed
sp.run(['git', 'apply', '--unidiff-zero', str(root/'ci'/'replay'/base/'f12cef1ec9335289955a966ce7efb4784b106843.diff')], check=True)
with tempfile.TemporaryDirectory() as d:
    trace = Path(d)/'trace'
    dest = json.dumps(str(trace))
    vite = Path('apps/desktop/vite.config.ts')
    code = vite.read_text(); assert code.count('  build: {') == 1
    vite.write_text(code.replace('  build: {','  build: { minify: false,'))
    for src in Path('apps/desktop/src').rglob('*.ts'):
        if '.test.' in src.name or '.spec.' in src.name: continue
        code = src.read_text()
        stamp = "__shadow: (new Error().stack || '').split('\\n').slice(1,12).map(x => x.trim().match(/^at (?:async )?([a-zA-Z_$][a-zA-Z_$.]*) /)?.[1] || '_').join(' '), "
        new = re.sub(r'(getConnectionFor(?:!|\?\.)?\(\{)',lambda m:m[1]+stamp, code)
        new = new.replace('getConnectionFor(route)', 'getConnectionFor({'+stamp+'...route})')
        if new != code: src.write_text(new)
    main = Path('apps/desktop/electron/main.ts')
    text = main.read_text()
    where = "ipcMain.handle('hermes:connection:for', async (event, payload) => {"
    assert text.count(where) == 1
    text = text.replace(where, where + f"\n if (payload?.connectionId === 'local' && /^[a-zA-Z0-9_$. ]{{1,500}}$/.test(payload.__shadow)) fs.appendFileSync({dest},'origin ' + payload.__shadow + '\\n')")
    wrapper = f'''function shadowRegistryDial(site: number, ...args: Parameters<typeof ensureRegistryBackend>) {{
  if (args[0] === 'local') fs.appendFileSync({dest}, 'caller ' + site + ' ' + (args[1] == null ? 0 : args[1] === 'default' ? 1 : 2) + '\\n')
  return ensureRegistryBackend(...args)
}}
'''
    text = ''.join(line.replace('ensureRegistryBackend(', f'shadowRegistryDial({i}, ') if 'function ensureRegistryBackend(' not in line else line for i,line in enumerate(text.splitlines(True),1)) + '\n' + wrapper
    markers = ['    const connection = await ensureLocalGateway(', '    localEntry.connectionPromise = dialPoolBackend(', '  entry.connectionPromise = dialPoolBackend(', '  const connection = await launchedProfiles.startLocally(profile, ensureLocalGateway,']
    for i, marker in enumerate(markers):
        assert text.count(marker) == 1
        text = text.replace(marker, f"  fs.appendFileSync({dest}, 'route {i} ' + JSON.stringify((new Error().stack || '').split('\\n').slice(1,10).map(x => [x.trim().match(/^at (?:async )?([a-zA-Z_$][a-zA-Z_$.]*) /)?.[1] || '',x.match(/:(\\d+):(\\d+)\\)?$/)?.slice(1) || []])) + '\\n')\n" + marker)
    main.write_text(text)
    py = Path('hermes_cli/gateway_runtime_start.py')
    text = py.read_text(); marker = '    home = profile_home.resolve()'
    assert text.count(marker) == 1
    py.write_text(text.replace(marker, f"    with open({dest}, 'a') as trace:\n        print('spawn', int(profile_home.parent.name == 'profiles'), file=trace)\n" + marker))
    file = Path('apps/desktop/e2e/fleet-rail-remote-primary.spec.ts')
    text = file.read_text(); marker = '  return new Set(servers.map(proc => proc.pid)).size'; assert text.count(marker) == 1
    file.write_text(text.replace(marker, f"  fs.appendFileSync({dest}, 'count ' + servers.length + ' ' + JSON.stringify(servers.map(p => [p.cmdline.includes('gateway run'),p.cmdline.includes(' serve'),sandboxProcessesOf(hermesHome).some(x => x.pid===p.pid)])) + '\\n')\n" + marker))
    sp.run(['just','desktop-build'], check=True, stdout=sp.DEVNULL)
    p = sp.run(['xvfb-run','-a','pnpm','exec','playwright','test','--workers=1','--retries=0','--reporter=list','e2e/fleet-rail-remote-primary.spec.ts'],cwd='apps/desktop',stdout=sp.PIPE,stderr=sp.STDOUT,text=True,errors='replace')
    for line in trace.read_text().splitlines() if trace.exists() else []:
        if re.fullmatch(r'(?:origin |caller \d+ [012]|route [0-3]|count \d+|spawn [01])[ a-zA-Z_$\d.,"\[\]]*',line) and len(line)<900: print(line)
    for line in p.stdout.splitlines():
        if re.fullmatch(r'\s*\d+ (?:failed|did not run|passed(?: \([0-9.sm]+\))?)',line): print(line.strip())
    raise SystemExit(p.returncode)
