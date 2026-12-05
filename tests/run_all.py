"""Every offline test, in one command. No API key needed.

    python tests/run_all.py

For the SIE-backed evaluations (which do need a key and spend credits):
    python tests/smoke_sie.py
    python tests/eval_intent.py
    python tests/eval_match.py
    python tests/eval_pipeline.py
"""
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
OFFLINE = ["test_offline.py", "test_pipeline_offline.py", "test_policy.py",
           "test_memory_guard.py", "test_live.py"]

fails = []
for name in OFFLINE:
    print(f"--- {name}")
    r = subprocess.run([sys.executable, "-W", "ignore::DeprecationWarning", str(HERE / name)],
                       capture_output=True, text=True)
    sys.stdout.write(r.stdout)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        fails.append(name)

print()
if fails:
    print(f"FAILED: {', '.join(fails)}")
    sys.exit(1)
print(f"all {len(OFFLINE)} offline test files passed")
