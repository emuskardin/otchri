MEMBERS = ("m1", "m2")


def names(requirements):
    return "".join(sorted(r[:3] for r in requirements)) or "-"


def abstract(raw):
    declared = [names(raw["declared"][m]) for m in MEMBERS]
    flags = []
    if raw["lock"] is None:
        locked = "no"
    else:
        recorded = [names(raw["recorded"].get(m, [])) for m in MEMBERS]
        locked = ",".join(recorded)
        if recorded != declared or sorted(raw["lock"]) != sorted(d for d in declared if d != "-"):
            flags.append("STALE")
    env = "none" if not raw["venv"] else "+".join(sorted(raw["installed"])) or "-"
    result = "ok" if raw["exit"] == 0 else "fail"
    return " ".join([result, f"m1={declared[0]}", f"m2={declared[1]}", f"lock={locked}", f"env={env}", *flags])
