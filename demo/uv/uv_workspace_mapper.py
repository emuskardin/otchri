MEMBERS = ("m1", "m2")


def bound(requirements):
    """The version bound on ota among some requirements: '-' none declared, 'any' unbounded."""
    for requirement in requirements:
        if requirement.startswith("ota"):
            return requirement[3:].replace(".0.0", "") or "any"
    return "-"


def major(version):
    return version.split(".")[0]


def abstract(raw):
    declared = {m: bound(raw["declared"][m]) for m in MEMBERS}
    lock, env = raw["lock"], raw["installed"]
    if raw["exit"] == 0:
        result = "ok"
    elif "No solution found" in raw["stderr"] or "are unsatisfiable" in raw["stderr"]:
        result = "unsat"
    else:
        result = "fail"

    flags = []
    if lock is None:
        locked = "no"
    else:
        recorded = {m: bound(raw["recorded"].get(m, [])) for m in MEMBERS}
        ota = "+".join(sorted(major(v) for v in lock.get("ota", []))) or "-"
        core = "+".join(sorted(major(v) for v in lock.get("otcore", []))) or "-"
        locked = f"{recorded['m1']},{recorded['m2']}:{ota}/{core}"
        if ota != core:
            flags.append("BROKEN-LOCK")
        allowed = {">=2": "2", "<2": "1", ">=1": ota, "any": ota}
        if recorded != declared or any(b != "-" and allowed[b] != ota for b in declared.values()):
            flags.append("STALE")

    installed = "none" if not raw["venv"] else "/".join(major(env.get(n, "-")) for n in ("ota", "otcore"))
    toml = [f"m1={declared['m1']}", f"m2={declared['m2']}"]
    return " ".join([result, *toml, f"lock={locked}", f"env={installed}", *flags])
