def abstract(raw):
    result = "ok" if raw["exit"] == 0 else "fail"

    def short(versions):
        return "+".join(v.split(".")[0] for v in versions)

    spec = {None: "-", "": "bare"}.get(raw["spec"], raw["spec"])
    lock = {None: "none", "empty": "empty"}.get(raw["lock"]) or raw["lock"].split(".")[0]
    env = "none" if not raw["venv"] else (short(raw["installed"]) or "empty")
    return f"{result} index={short(raw['published'])} spec={spec} lock={lock} env={env}"
