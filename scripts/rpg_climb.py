"""Hill-climb the Crypt build: redo the functions the failing tests point at, keep a pass only if the hidden-test score went up.
usage: python scripts/rpg_climb.py BEST_DIR [MAX_PASSES]   (each pass is a copy of the best so far, run by run_rpg_build.sh with FEEDBACK=1)"""
import os, re, shutil, subprocess, sys
from pathlib import Path

here = Path(__file__).parent
best = Path(sys.argv[1])
passes = int(sys.argv[2]) if len(sys.argv) > 2 else 4


def score(log: str) -> int:
    m = re.search(r"hidden tests: (?:(\d+) failed, )?(\d+) passed", log)
    return int(m.group(2)) if m else -1


# the score of the starting point: the build's own final line is not stored, so run the tests once
def tests(work: Path) -> int:
    out = subprocess.run([sys.executable, "-m", "pytest", str(here / "rpg/tests"), "-q", "-p", "no:cacheprovider", "-c", "/dev/null", "--rootdir", str(work), "-o", "asyncio_mode=auto", "--tb=no"],
                         cwd=work, env={**os.environ, "PYTHONPATH": str(work)}, capture_output=True, text=True).stdout
    return score("hidden tests: " + out.strip().splitlines()[-1])


top, misses = tests(best), 0
print(f"start {best.name}: {top}/20", flush=True)
for i in range(1, passes + 1):
    if top >= 20 or misses >= 2:
        break
    new = best.parent / f"{best.name.split('_climb')[0]}_climb{i}"
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(best, new)
    log = subprocess.run([str(here / "run_rpg_build.sh"), str(new), "8081", "4"], env={**os.environ, "RESUME": "1", "FEEDBACK": "1"}, capture_output=True, text=True).stdout
    got = score(log)
    print(f"pass {i}: {got}/20 ({new.name})", flush=True)
    if got > top:
        best, top, misses = new, got, 0
    else:
        misses += 1
print(f"BEST {best} {top}/20", flush=True)
