"""统一测试入口：跑全部 tests/test_*.py（含非 test_regression_ 命名的用例），汇总结果。

背景：tests/test_holdings_cancel_alerts.py 因不在 test_regression_* 命名循环里，
带病跑了一周才暴露（2026-12-20 v2.0.48）。此后一律用本入口跑全量：

    backend/.venv/bin/python tests/run_all.py

用法：退出码 0 = 全部通过；1 = 有失败（打印失败清单）。
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PER_FILE_TIMEOUT = 600  # 秒；全市场回测类用例留足余量


def main() -> int:
    files = sorted(f for f in ROOT.glob("test_*.py") if f.is_file())
    if not files:
        print("未找到测试文件")
        return 1
    failed: list[str] = []
    t_start = time.time()
    for f in files:
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, str(f)], capture_output=True,
                               text=True, timeout=PER_FILE_TIMEOUT, cwd=ROOT.parent)
            ok = r.returncode == 0
        except subprocess.TimeoutExpired:
            r = None
            ok = False
        tail = ""
        if r is not None:
            out = (r.stdout or "") + (r.stderr or "")
            lines = [ln for ln in out.strip().splitlines() if ln.strip()]
            tail = lines[-1][:90] if lines else ""
        tag = "OK  " if ok else "FAIL"
        print(f"[{tag}] {f.name} ({time.time() - t0:.1f}s) {tail}")
        if not ok:
            failed.append(f.name)
    print(f"\n总计 {len(files)} 个测试文件，耗时 {time.time() - t_start:.0f}s，"
          f"失败 {len(failed)} 个" + (f"：{failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
