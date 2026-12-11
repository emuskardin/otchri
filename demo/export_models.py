"""Write the learned models of a recorded session to a demo's learned_models/ folder.

    uv run python demo/export_models.py --project demo/shop/project/run-XXXXXX --out demo/shop/learned_models \
        --job shop=job_3f1abad6

Each model is written twice: NAME.txt (per state: how it is reached, its moves and self-loops, with the agent's
state labels when it gave any) and NAME.dot (Graphviz). Without --job, every finished job is listed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from otchri.analysis.model import labels_for_snapshot, to_dot, to_text


def finished_jobs(db: Path) -> dict[str, dict]:
    """Read final models and their labels from the event store.

    :param db: SQLite event store for the recorded project.
    :return: Model, parameters, and state labels keyed by job ID.
    """
    con = sqlite3.connect(db)
    jobs: dict[str, dict] = {}
    sql = "SELECT id, kind, data FROM events WHERE kind IN ('learning', 'labels') ORDER BY id"
    for event_id, kind, data in con.execute(sql):
        e = json.loads(data)
        job = jobs.setdefault(e["job"], {})
        if kind == "labels":
            job.setdefault("label_events", []).append({"id": event_id, "data": e})
        elif e["type"] == "started":
            job["params"] = e["params"]
        elif e["type"] == "final" or (e["type"] == "time_limit" and "model" in e):
            job["model"] = e["model"]  # a time-limited job keeps its hypothesis only when it is likely final
            job["status"] = e["type"]
            job["model_event"] = event_id
    con.close()
    finished = {j: v for j, v in jobs.items() if "model" in v}
    for job in finished.values():
        job["labels"] = labels_for_snapshot(job["model"], job.pop("model_event"), job.pop("label_events", []))
    return finished


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--job", action="append", default=[], metavar="NAME=JOB_ID")
    args = ap.parse_args()
    jobs = finished_jobs(args.project / "otchri.sqlite")
    if not args.job:
        for jid, j in jobs.items():
            print(jid, len(j["model"]["states"]), "states", j["status"], j["params"]["adapter_id"],
                  j["params"]["alphabet"])
        return
    args.out.mkdir(parents=True, exist_ok=True)
    for spec in args.job:
        name, jid = spec.split("=", 1)
        job = jobs[jid]
        (args.out / f"{name}.txt").write_text(to_text(job["model"], job.get("labels")) + "\n")
        (args.out / f"{name}.dot").write_text(to_dot(job["model"]) + "\n")
        print(f"{name}: {len(job['model']['states'])} states ({jid})")


if __name__ == "__main__":
    main()
