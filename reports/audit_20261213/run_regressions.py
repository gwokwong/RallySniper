"""Run existing standalone regressions in disposable copies; never send mail."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'reports/audit_20261213'
PYTHON = ROOT / 'backend/.venv/bin/python'


def run(test):
    with tempfile.TemporaryDirectory(prefix='gupiao_audit_') as td:
        root = Path(td)
        for part in ('app', 'tests'):
            shutil.copytree(ROOT / 'backend' / part, root / 'backend' / part,
                            ignore=shutil.ignore_patterns('__pycache__'))
        for file in (root / 'backend').rglob('*.py'):
            file.write_text(file.read_text().replace(str(ROOT), str(root)))
        shutil.copy(ROOT / 'VERSION', root / 'VERSION')
        (root / 'frontend').symlink_to(ROOT / 'frontend', target_is_directory=True)
        data = root / 'backend/data'
        data.mkdir()
        if test.name == 'test_regression_20261125.py':
            (data / 'kline_cache').symlink_to(ROOT / 'backend/data/kline_cache', target_is_directory=True)
        config = json.loads((ROOT / 'backend/data/config.json').read_text())
        config['notification'] = []
        (data / 'config.json').write_text(json.dumps(config))
        wrapper = root / 'run.py'
        wrapper.write_text(
            'import sys, runpy\n'
            'def guard(event, args):\n'
            '    if event == "socket.connect":\n'
            '        raise OSError("audit: network disabled")\n'
            'sys.addaudithook(guard)\n'
            f'sys.path.insert(0, {str(root / "backend")!r})\n'
            f'runpy.run_path({str(root / "backend/tests" / test.name)!r}, run_name="__main__")\n'
        )
        try:
            result = subprocess.run([str(PYTHON), str(wrapper)], cwd=root / 'backend',
                                    env={**os.environ, 'TZ': 'Asia/Shanghai',
                                         'PYTHONUNBUFFERED': '1'},
                                    capture_output=True, text=True, timeout=120)
            log = result.stdout + result.stderr
            code = result.returncode
        except subprocess.TimeoutExpired as exc:
            log = str(exc.stdout) + str(exc.stderr)
            code = 124
        (OUT / (test.stem + '.log')).write_text(log)
        record = {'test': test.name, 'returncode': code,
                  'tail': log.splitlines()[-6:]}
        print(json.dumps(record, ensure_ascii=False), flush=True)
        return record


if __name__ == '__main__':
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, sorted((ROOT / 'backend/tests').glob('test_*.py'))))
    (OUT / 'regressions.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(f'PASS={sum(r["returncode"] == 0 for r in results)}/{len(results)}')
