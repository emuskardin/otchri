def abstract(raw):
    result = "ok" if raw["exit"] == 0 else f"exit{raw['exit']}"
    declared = "n" if not raw["declared"] else ("y" if raw["bounded"] else "bare")
    lock = {None: "none", "empty": "empty", "with_dep": "dep"}[raw["lock"]]
    env = "none" if not raw["venv"] else ("dep" if raw["installed"] else "empty")
    return f"{result} decl={declared} lock={lock} env={env}"
