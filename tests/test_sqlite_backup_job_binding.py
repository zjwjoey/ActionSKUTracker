"""CI_SAFE: scheduled backup must bind the actual data root, not its code root."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PWSH = shutil.which('pwsh') or shutil.which('powershell')
pytestmark = pytest.mark.skipif(not PWSH, reason='PowerShell unavailable')
RUNNER = Path(__file__).resolve().parents[1] / 'scripts' / 'run_sqlite_backup_job.ps1'


def test_scheduled_job_binds_explicit_data_root(tmp_path):
    source = tmp_path / 'release'
    package = source / 'src' / 'action_tracker'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('', encoding='utf8')
    (package / '__main__.py').write_text(
        'import json,os,sys; print(json.dumps({"root":os.environ["ACTION_TRACKER_PROJECT_ROOT"],"args":sys.argv[1:]}))',
        encoding='utf8',
    )
    data = tmp_path / 'data'
    (data / 'config').mkdir(parents=True)
    config = data / 'config' / 'settings.yaml'
    config.write_text('paths: {}\n', encoding='utf8')
    env = os.environ.copy()
    env['ACTION_TRACKER_PROJECT_ROOT'] = str(tmp_path / 'wrong-inherited-root')
    result = subprocess.run([PWSH, '-NoProfile', '-File', str(RUNNER), '-PythonPath', sys.executable,
                             '-CodeRoot', str(source), '-Config', str(config), '-ProjectRoot', str(data)],
                            env=env, capture_output=True, text=True, encoding='utf8')
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert Path(payload['root']) == data
    assert payload['args'] == ['backup', '--config', str(config), 'run']
