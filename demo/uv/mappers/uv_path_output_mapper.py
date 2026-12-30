def short(lib):
    """One otlib entry: mode, major version, whether it depends on otdep, and for a copy the code value."""
    if lib is None:
        return "-"
    text = f"{lib['mode'][0]}{lib['version'][0] if lib['version'] else '?'}{'+dep' if lib['dep'] else ''}"
    return text + (f"/code{lib['code']}" if lib.get("code") else "")


def abstract(raw):
    source, declared, lock, installed = raw["source"], raw["declared"], raw["lock"], raw["installed"]
    result = "ok" if raw["exit"] == 0 else "fail"
    src = f"v{source['version']}{'+dep' if source['dep'] else ''}/code{source['code']}"
    locked = "no" if lock is None else short(lock["otlib"]) + (",otdep" if lock["otdep"] else "")
    env = "none" if not raw["venv"] else short(installed["otlib"]) + (",otdep" if installed["otdep"] else "")

    flags = []
    current = (str(source["version"]), source["dep"])
    if lock is not None:
        entry = lock["otlib"]
        matches = entry is None if declared is None else (
            entry is not None
            and entry["mode"] == declared
            and entry["dep"] == source["dep"]
            # an editable entry may leave the version out
            and (entry["version"] is None or entry["version"][0] == current[0])
        )
        if not matches or lock["otdep"] != bool(declared and source["dep"]):
            flags.append("STALE-LOCK")
    if raw["venv"]:
        lib = installed["otlib"]
        matches = lib is None if declared is None else (
            lib is not None and lib["mode"] == declared and (lib["version"][0], lib["dep"]) == current
        )
        if not matches or installed["otdep"] != bool(declared and source["dep"]):
            flags.append("STALE-ENV")
        if lib is not None and lib["mode"] == "path" and lib["code"] != source["code"]:
            flags.append("OLD-CODE")
    return " ".join([result, f"src={src}", f"toml={declared or '-'}", f"lock={locked}", f"env={env}", *flags])
