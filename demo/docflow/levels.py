"""The three abstraction levels of the docflow demo and the specification they are checked against.

Every level uses the same adapter. A level is a set of adapter actions (the alphabet) and its mappers in the order
they are tried: the first is the one written first, a later one is the fix a refinement report asks for. The input
partition (how the classes of ``edit`` are grouped) is not fixed here: it starts coarse and is split when Otchri
reports a conflict between parameter classes, and the split carries over to the next level.
"""

from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAPTER = HERE / "adapter.py"
TARGET = HERE / "target.py"
MAPPERS = HERE / "mappers"

LEVELS = [
    {"name": "coarse", "actions": ["edit", "submit", "approve_bob", "publish"],
     "mappers": ["coarse.py"]},
    {"name": "middle", "actions": ["edit", "submit", "approve_bob", "reject", "withdraw", "publish"],
     "mappers": ["middle_first.py", "middle.py"]},
    {"name": "fine", "actions": ["edit", "submit", "approve_bob", "approve_alice", "reject", "withdraw", "publish"],
     "mappers": ["fine.py"]},
]

# The specification's rules, one per planted bug, passed to every level. Patterns are searched in "input / output".
PROPERTIES = [
    {"name": "B1 publish needs an approval of the current text", "kind": "requires",
     "target": "^publish / ok", "requires": "^approve_bob / ok", "reset": "^edit.* / ok"},
    {"name": "B2 no internal errors", "kind": "never", "target": "/ 500"},
    {"name": "B3 the published text is complete", "kind": "never", "target": "truncated"},
]
BUGS = {p["name"]: p["name"].split()[0] for p in PROPERTIES}  # property name -> bug id
TITLES = {"B1": "An approved document can still be edited, and the unreviewed text gets published",
          "B2": "Submitting an approved document answers 500 internal",
          "B3": "Publishing truncates a long text"}
