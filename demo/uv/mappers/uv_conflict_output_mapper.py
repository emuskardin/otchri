import re

NEEDS = {("ota", "1.0.0"): 1, ("ota", "2.0.0"): 2, ("otb", "1.0.0"): 1}


def versions(found):
    return "/".join(found.get(n, "-").split(".")[0] for n in ("ota", "otb", "otcore"))


def abstract(raw):
    declared = {}
    for requirement in raw["declared"]:
        name, bound = re.fullmatch(r"([a-z]+)(.*)", requirement).groups()
        declared[name] = bound.replace(".0.0", "")
    toml = ",".join(n + declared[n] for n in sorted(declared)) or "-"
    solvable = not ("otb" in declared and declared.get("ota") == ">=2")
    lock, env = raw["lock"], raw["installed"]

    if raw["exit"] == 0:
        result = "ok"
    elif "No solution found" in raw["stderr"]:
        result = "unsat"
    else:
        result = "fail"

    flags = []
    if result == "unsat" and solvable and "otb" in declared:
        flags.append("UNSAT-BUT-SOLVABLE")
    if lock is not None:
        # every locked package must get the otcore version it needs
        core = lock.get("otcore", "0").split(".")[0]
        if any((n, v) in NEEDS and str(NEEDS[n, v]) != core for n, v in lock.items()):
            flags.append("BROKEN-LOCK")

    locked = "no" if lock is None else versions(lock)
    installed = "none" if not raw["venv"] else versions(env)
    return " ".join([result, f"toml={toml}", f"lock={locked}", f"env={installed}", *flags])
