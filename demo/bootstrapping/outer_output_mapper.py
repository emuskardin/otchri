"""Output mapper of the outer Otchri: `reply | state`, with a word in capitals for what should never happen.

CRASH is an error the server did not mean, CHANGED a refused call that changed the state, LOST what a restart lost, and
READ-ERR a read-only tool that fails. SHOW is the part of the state in the output; learn.py sets it for each feature.
"""
import json
import re

MEANT = (
    "NoInputMapper",
    "NoOutputMapper",
    "BudgetExceeded",
    "WorkerError",
    "WorkerTimeout",
    "ValueError",
    "FileNotFoundError",
)
SHOW = ("ad", "map", "groups", "exps", "bugs", "budget", "world")  # replaced per feature
FILES = {"box": "a", "box2": "a2", "boxb": "b"}


def norm(text):
    text = re.sub(r"Error executing tool \w+: ", "", text)
    text = re.sub(r"(ad|mp|experiment|batch|job)_[0-9a-f]{6,}", r"\1", text)
    text = re.sub(r"/[\w./-]+/(\w+\.py)", r"\1", text)
    text = re.sub(r"/[\w./-]{8,}", "PATH", text)
    text = re.sub(r"\bb1\b", "bONE", re.sub(r"\bb2\b", "bTWO", text))  # keep which one
    return re.sub(r"\d+(\.\d+)?", "#", text)


def digest(s):
    d = {}
    ads = s["input_mappers"] or []
    cur = [x for x in ads if x.get("current")]
    files = [(x.get("origin") or "?").split("/")[-1][:-3] for x in cur]
    d["ad"] = ",".join(FILES.get(file, "?") for file in files) or "-"
    m = s["overview"].get("output_mapper")
    d["map"] = m["path"].split("/")[-1][:-3] if m else "-"
    d["groups"] = "/".join(k for k in sorted((s["groups"] or {}).get("inputs", {})) if k.startswith("put"))
    d["exps"] = ",".join(f"{e['status']}{e['states'] or ''}" for e in s["experiments"] or []) or "-"
    d["bugs"] = ",".join(f"{b['id']}:{b.get('category') or '?'}{'>' + b['same_as'] if b.get('same_as') else ''}"
                         for b in (s["suspected_bugs"] or [])) or "-"
    lim = (s["budget"] or {}).get("limits") or {}
    left = (s["budget"] or {}).get("remaining") or {}
    d["budget"] = "-" if not lim else "spent" if any(v is not None and v <= 0 for v in left.values()) else "left"
    d["world"] = ",".join(w for w in s["world"]) or "-"
    ob = s["observations"]
    d["conf"] = "conf" if ob.get("conflicts") else "ok" if "ERROR" not in ob else "err"
    return d


def steady(s):
    """What a restart, and a refused call, must leave as it was."""
    out = {k: v for k, v in digest(s).items() if k != "world"}
    out["models"] = s["models"]
    out["input_mappers"] = s["input_mappers"]
    out["bugs_full"] = s["suspected_bugs"]
    out["limits"] = (s["budget"] or {}).get("limits")
    out["status"] = [{k: v for k, v in x.items() if k in ("status", "refinement_report", "model_status", "properties",
                     "suspicious", "merge_candidates", "suspected_bugs", "hypothesis_states")} for x in s["status"]]
    return out


def reply(raw):
    r = raw["reply"]
    if not r["ok"]:
        t = norm(r["text"])
        return ("" if t.startswith(MEANT) else "CRASH ") + "ERR " + t[:70]
    d = r["data"]
    if raw.get("restart"):
        return "restarted"
    if d is None:
        return r["text"][:20] + (status(raw["status"]) if raw.get("status") else "")
    if raw.get("status"):
        return status(raw["status"])
    out = []
    if "matches" in d:
        out.append(f"matches={d['matches']}")
    if "holds" in d:
        out.append(f"holds={d['holds']}")
    if "equivalent" in d:
        out.append(f"equiv={d['equivalent']}")
    if "judged" in d and "category" in d:
        out.append(f"judged={'+'.join(d['judged'])}:{d['category']}")
    elif "judged" in d:
        out.append("judged=" + "+".join(sorted(map(str, d["judged"]))))
    if isinstance(d.get("found"), list):
        out.append("found=" + (",".join(sorted({k for g in d["found"] for p in g["places"]
                   for k in ("suspected_bug", "model_error", "not_confirmed") if k in p})) or "none"))
    if isinstance(d.get("same_as"), dict):
        out.append("same_as=" + ",".join(f"{k}={norm(str(v))[:50]}" for k, v in sorted(d["same_as"].items())
                                          if k in ("accepted", "reused", "inherited", "compatible", "reason", "error",
                                                   "verdict", "refused")))
    v = d.get("validation") or {}
    if v:
        out.append(("failed " if v.get("failed") else "") + ("notrun" if v.get("not_run") else "valid"))
    if d.get("steps") and isinstance(d["steps"], list):
        out.append("out=" + ",".join(str(x.get("output", x.get("raw"))) for x in d["steps"]))
    if "status" in d:
        out.append(str(d["status"]))
    if "error" in d:
        out.append("error=" + norm(str(d["error"]))[:60])
    if "counts" in d:
        out.append("counts=" + ",".join(k for k, n in sorted(d["counts"].items()) if n))
    if "output_mapper_stable" in d:
        out.append(f"stable={d['output_mapper_stable']}")
    if "behaviour_classes" in d:
        out.append(f"classes={d['behaviour_classes']}")
    return " ".join(out) or "ok"


def status(s):
    if "ERROR" in s:
        return "STATUS-ERR " + norm(s["ERROR"])[:80]
    out = s.get("status", "?")
    if s.get("batch_id"):
        return "batch " + out
    rep = s.get("refinement_report") or {}
    if rep:
        out += f"({rep.get('kind')}/{rep.get('cause')})"
    if s.get("error"):
        out += " error=" + norm(str(s["error"]))[:70]
    if s.get("properties"):
        out += " props=" + ",".join(str(p.get("status", p.get("verdict", p)) if isinstance(p, dict) else p)
                                     for p in (s["properties"].values() if isinstance(s["properties"], dict)
                                               else s["properties"]))[:40]
    return out


def flags(raw):
    out = []
    b, a = steady(raw["before"]), steady(raw["after"])
    if raw.get("restart") and "running" not in b["exps"]:
        moved = [k for k in b if a[k] != b[k]]
        if moved:
            out.append("LOST(" + ",".join(moved) + ")")
    elif not raw["reply"]["ok"] and "running" not in b["exps"]:
        moved = [k for k in b if a[k] != b[k]]
        if moved:
            out.append("CHANGED(" + ",".join(moved) + ")")
    for k, v in raw["after"].items():
        text = json.dumps(v)
        if k == "models":
            continue  # an experiment without a model says so
        if '"ERROR"' in text and k != "observations":
            out.append(f"READ-ERR({k})")
        elif (
            '"ERROR"' in text
            and "NoOutputMapper" not in text
            and "NoInputMapper" not in text
            and "WorkerError" not in text
        ):
            out.append(f"READ-ERR({k})")
    return out


def abstract(raw):
    if raw.get("bounded"):
        return "(bounded)"
    d = digest(raw["after"])
    return " ".join([reply(raw), *flags(raw)]) + " | " + " ".join(d[k] for k in SHOW)
