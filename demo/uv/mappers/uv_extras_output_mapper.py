def abstract(raw):
    result = "ok" if raw["exit"] == 0 else "fail"
    lock = raw["lock"]
    locked = "no" if lock is None else f"{lock['extra']}/{lock['group']}"
    env = "none" if not raw["venv"] else ("dep" if raw["installed"] else "empty")
    return f"{result} toml={raw['extra']}/{raw['group']} lock={locked} env={env}"
