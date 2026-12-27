def specs(label, found):
    return f" {label}=[{','.join(sorted(found)).replace('==', '=')}]"


def abstract(raw):
    result = "ok" if raw["exit"] == 0 else raw["error"] or "fail"
    if "Unsatisfiable" in result:
        result = "unsat"
    shown = specs("file", raw["file"]) if "file" in raw else ""
    shown += specs("requested", raw["requested"]) if "requested" in raw else ""
    if not raw["exists"]:
        return f"{result} env=none{shown}"
    installed = ",".join(f"{n}{v.split('.')[0]}" for n, v in sorted(raw["installed"].items()))
    return f"{result} env={{{installed}}}{shown}"
