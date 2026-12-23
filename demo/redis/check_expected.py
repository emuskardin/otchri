"""Compare the run_word results in a driver output file with an expected-outputs file.
usage: check_expected.py EXPECTED.json DRIVER.out"""
import json
import re
import sys
from pathlib import Path

expected = json.loads(Path(sys.argv[1]).read_text())
text = Path(sys.argv[2]).read_text()
runs = []
for blk in text.split("=== run_word")[1:]:
    steps = re.findall(r'"input": "(\w+)",\s*"output": "([^"]*)"', blk)
    runs.append(([i for i, _ in steps], [o for _, o in steps]))
bad = 0
for exp in expected:
    got = next((o for i, o in runs if i == exp["inputs"]), None)
    ok = got == exp["outputs"]
    bad += not ok
    print("OK  " if ok else "DIFF", " ".join(exp["inputs"]), "--", exp["why"])
    if not ok:
        print("     expected:", exp["outputs"], "\n     got:     ", got)
print(f"{len(expected) - bad} of {len(expected)} as expected")
