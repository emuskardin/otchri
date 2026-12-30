"""The five abstraction levels of DocFlow and the specification they are checked against.

The first four levels use input_mapper.py. The first three run the service without revisions, so they see no rev,
review_rev or carol. The fourth loads input_mapper.py again with ``revisions`` on: a new configuration is a new
input mapper,
with no stored traces, since every response now shows the revision. The fifth loads input_mapper_coauthors.py as a later
version of the fourth's (``same_as``), so its stored traces carry over. A level is a set of input mapper actions (the
alphabet), its output mappers in the order they are tried (the first is the one written first, a later one is the fix a
refinement report asks for), the specification rules it is checked against and, for the last, values to fuzz. The
input partition (how the classes of ``edit`` are grouped) is not fixed here: it starts coarse and is split when
Otchri reports a conflict between parameter classes, and the split carries over to the next level.
"""

from pathlib import Path

HERE = Path(__file__).resolve().parent
INPUT_MAPPER = HERE / "input_mapper.py"
COAUTHORS_INPUT_MAPPER = HERE / "input_mapper_coauthors.py"
TARGET = HERE / "target.py"
OUTPUT_MAPPERS = HERE / "output_mappers"

# The specification's rules, one per bug a learned model shows. Patterns are searched in "input / output".
PROPERTIES = [
    {"name": "B1 publish needs an approval of the current text", "kind": "requires",
     "target": "^publish / ok", "requires": "^approve_bob / ok", "reset": "^edit.* / ok"},
    {"name": "B2 no internal errors", "kind": "never", "target": "/ 500"},
    {"name": "B3 the published text is complete", "kind": "never", "target": "truncated"},
    {"name": "B4 a submission is reviewed at its current revision", "kind": "never",
     "target": "^submit / .*stale_review"},
    {"name": "B5 an edit based on an old revision is refused", "kind": "absent_after",
     "trigger": r"^edit\[.*\] / ok", "target": "^edit_carol / ok", "release": "^read_carol / ok"},
]

FINE = ["edit", "submit", "approve_bob", "approve_alice", "reject", "withdraw", "publish"]
# Values outside the classes, after learning (fuzz_values): the inputs fuzzed, and the bug a reproduced deviation
# stands for when its output at the divergence matches the pattern (a short text published shorter).
FUZZ = {"inputs": ["edit[short]"], "bugs": {"B6": "truncated"}}

LEVELS = [
    {"name": "coarse", "actions": ["edit", "submit", "approve_bob", "publish"],
     "output_mappers": ["coarse.py"], "properties": PROPERTIES[:3]},
    {"name": "middle", "actions": ["edit", "submit", "approve_bob", "reject", "withdraw", "publish"],
     "output_mappers": ["middle_first.py", "middle.py"], "properties": PROPERTIES[:3]},
    {"name": "fine", "actions": FINE, "output_mappers": ["fine.py"], "properties": PROPERTIES[:3]},
    {
        "name": "revisions",
        "input_mapper": INPUT_MAPPER,
        "config": {"revisions": True},
        "actions": FINE,
        "output_mappers": ["revisions_first.py", "revisions.py"],
        "properties": PROPERTIES[:4],
    },
    {
        "name": "coauthors",
        "input_mapper": COAUTHORS_INPUT_MAPPER,
        "same_as": True,
        "actions": [*FINE, "edit_carol", "read_carol"],
        "output_mappers": ["revisions.py"],
        "properties": PROPERTIES,
        "fuzz": FUZZ,
    },
]

BUGS = {p["name"]: p["name"].split()[0] for p in PROPERTIES}  # property name -> bug id
TITLES = {"B1": "An approved document can still be edited, and the unreviewed text gets published",
          "B2": "Submitting an approved document answers 500 internal",
          "B3": "Publishing truncates a long text",
          "B4": "A resubmission after a rejection reopens the old review, of the rejected revision",
          "B5": "An edit of a rejected document skips the revision check, so an old revision overwrites a newer one",
          "B6": "Publishing keeps only the first line of a text with a line break"}
