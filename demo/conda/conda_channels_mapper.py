def abstract(raw):
    result = "ok" if raw["exit"] == 0 else raw["error"] or "fail"
    if "Unsatisfiable" in result:
        result = "unsat"
    installed = ",".join(f"{n}{v.split('.')[0]}@{c}" for n, (v, c) in sorted(raw["installed"].items()))
    return f"{result} env={{{installed}}}"
