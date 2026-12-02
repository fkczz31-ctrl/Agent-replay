"""Replace the stable local runtime, preserving task configuration and logs."""
from pathlib import Path
import os
import plistlib
import subprocess
import shutil
import tempfile
from relay import ROOT, VERSION, Relay, resolve_cli
from console import console_plist, console_job, health, verified_console_pid, stop_console

label = 'com.frankchen.agentrelay'
cli_path = resolve_cli()
path = Path.home() / 'Library/LaunchAgents' / (label + '.plist')
r = Relay()
runtime = Path.home() / '.local/share/agentrelay'
runtime.mkdir(parents=True, exist_ok=True)
release_runtime = runtime / 'current'
staging = Path(tempfile.mkdtemp(prefix='.install-', dir=runtime))
backup = runtime / '.previous'
if backup.exists():
    raise RuntimeError('Previous installation backup exists; inspect before replacing: ' + str(backup))
for asset in ('relay.py', 'console.py', 'console.html'):
    source = ROOT / asset
    shutil.copy2(source, staging / asset)
    if source.read_bytes() != (staging / asset).read_bytes():
        raise RuntimeError('Runtime copy verification failed: ' + asset)
subprocess.run(['/usr/bin/python3', '-m', 'py_compile', str(staging / 'relay.py'),
                str(staging / 'console.py')], check=True)
if not (r.data / 'config.json').exists():
    r.save_config(r.config())
job = {
    'Label': label,
    'ProgramArguments': ['/usr/bin/python3', str(release_runtime / 'relay.py'), 'tick'],
    'WorkingDirectory': str(release_runtime),
    'StartInterval': 60,
    'RunAtLoad': True,
    'ProcessType': 'Background',
    'StandardOutPath': str(r.data / 'service.log'),
    'StandardErrorPath': str(r.data / 'service-error.log'),
}
path.parent.mkdir(parents=True, exist_ok=True)
previous_plist = path.read_bytes() if path.exists() else None
web_path = console_plist()
previous_web_plist = web_path.read_bytes() if web_path.exists() else None
domain = 'gui/' + str(os.getuid())
# Validate ownership before stopping any working service.
web_health = health()
if web_health:
    verified_console_pid(web_health)
if web_path.exists():
    subprocess.run(['launchctl', 'bootout', domain, str(web_path)], capture_output=True)
stop_console()
subprocess.run(['launchctl', 'bootout', domain, str(path)], capture_output=True)
if release_runtime.exists():
    release_runtime.rename(backup)
staging.rename(release_runtime)
try:
    path.write_bytes(plistlib.dumps(job))
    web_path.write_bytes(plistlib.dumps(console_job(release_runtime, r.data)))
    subprocess.run(['launchctl', 'bootstrap', domain, str(path)], check=True)
    subprocess.run(['launchctl', 'bootstrap', domain, str(web_path)], check=True)
except Exception:
    for job_path in (path, web_path):
        subprocess.run(['launchctl', 'bootout', domain, str(job_path)], capture_output=True)
    shutil.rmtree(release_runtime)
    if backup.exists():
        backup.rename(release_runtime)
    if previous_plist:
        path.write_bytes(previous_plist)
        subprocess.run(['launchctl', 'bootstrap', domain, str(path)], check=True)
    if previous_web_plist:
        web_path.write_bytes(previous_web_plist)
        subprocess.run(['launchctl', 'bootstrap', domain, str(web_path)], check=True)
    elif web_path.exists():
        web_path.unlink()
    raise
for launcher in ROOT.glob('*.command'):
    launcher.chmod(0o755)
subprocess.run(['/usr/bin/python3', str(release_runtime / 'console.py'), 'open'], check=True)
for obsolete in (backup, runtime / 'versions', ROOT / 'versions'):
    if obsolete.is_dir():
        shutil.rmtree(obsolete)
legacy = runtime / 'relay.py'
if legacy.is_file():
    legacy.unlink()
print('AgentRelay ' + VERSION + ' 已安装并打开，固定位置：' + str(release_runtime))
print('已保留任务名单、守护开关、恢复记录和日志。')
print('旧版本副本已清理，后台已立即开始巡检。')
