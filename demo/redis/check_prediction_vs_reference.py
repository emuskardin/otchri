"""Run the words of an expected-outputs file on the Python reference (no Redis) and say where it disagrees.
usage: python3 -I check_prediction_vs_reference.py EXPECTED.json [REFERENCE.py]
The reference is a file in this folder, by default ref_two_clients_adapter.py; its adapter class is the one it defines.
Both the file and the reference are one reading of the rules, so agreement only shows they are consistent."""
import importlib.util
import json
import os
import sys
from pathlib import Path

here = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(here, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ref = load("ref", sys.argv[2] if len(sys.argv) > 2 else "ref_two_clients_adapter.py")
mapper = load("mapper", "redis_mapper.py")
adapter_class = next(v for v in vars(ref).values()
                     if isinstance(v, type) and issubclass(v, ref.Adapter) and v is not ref.Adapter)
adapter = adapter_class.__new__(adapter_class)
expected = json.loads(Path(sys.argv[1]).read_text())
bad = 0
for e in expected:
    adapter.reset()
    got = [mapper.abstract(getattr(adapter, i)()) for i in e["inputs"]]
    if got != e["outputs"]:
        bad += 1
        print("DIFF", e["inputs"], "\n  predicted:", e["outputs"], "\n  reference:", got)
print(f"the reference agrees with {len(expected) - bad} of {len(expected)} predictions")
