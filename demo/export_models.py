"""Write the learned models of a recorded session to a demo's learned_models/ folder.

    uv run python demo/export_models.py --project demo/shop/project/run-XXXXXX --out demo/shop/learned_models \
        --experiment shop=job_3f1abad6

Each model is written as Graphviz, NAME.dot. Without --experiment, every finished experiment is listed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from otchri.analysis.model import to_dot


def finished_experiments(db: Path) -> dict[str, dict]:
    """Read final models from the event store.

    :param db: SQLite event store for the recorded project.
    :return: Model, parameters and status keyed by experiment ID.
    """
    con = sqlite3.connect(db)
    experiments: dict[str, dict] = {}
    for (data,) in con.execute("SELECT data FROM events WHERE kind = 'learning' ORDER BY id"):
        e = json.loads(data)
        experiment = experiments.setdefault(e["job"], {})  # the name an experiment is saved under
        if e["type"] == "started":
            experiment["params"] = e["params"]
        elif e["type"] == "final" or (e["type"] == "time_limit" and "model" in e):
            # a time-limited experiment keeps its hypothesis only when it is likely final
            experiment["model"] = e["model"]
            experiment["status"] = e["type"]
    con.close()
    return {j: v for j, v in experiments.items() if "model" in v}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--experiment", action="append", default=[], metavar="NAME=EXPERIMENT_ID")
    args = ap.parse_args()
    experiments = finished_experiments(args.project / "otchri.sqlite")
    if not args.experiment:
        for jid, j in experiments.items():
            print(jid, len(j["model"]["states"]), "states", j["status"], j["params"]["input_mapper_id"],
                  j["params"]["alphabet"])
        return
    args.out.mkdir(parents=True, exist_ok=True)
    for spec in args.experiment:
        name, jid = spec.split("=", 1)
        experiment = experiments[jid]
        (args.out / f"{name}.dot").write_text(to_dot(experiment["model"]) + "\n")
        print(f"{name}: {len(experiment['model']['states'])} states ({jid})")


if __name__ == "__main__":
    main()
