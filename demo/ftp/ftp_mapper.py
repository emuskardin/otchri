"""Output symbol: reply codes, data received, disk changes, verdict."""


def _short(path):
    return path.replace("home/alice/", "~/")


def abstract(raw):
    if raw.get("bounded"):
        return "- bounded OK"
    if "noop" in raw:
        return f"- {raw['noop']} OK"
    parts = []
    for step in raw["steps"]:
        piece = ",".join(str(c) for c in step["replies"]) or ("closed" if step.get("closed") else "noreply")
        if step["replies"] and step.get("closed"):
            piece += ",closed"
        for item in step.get("data", []):
            stale = "stale " if item.get("stale") else ""
            if "list" in item:
                piece += f" {stale}list[{' '.join(item['list'])}]"
            elif item["data"] == "none":
                piece += f" {stale}dc-closed"
            else:
                piece += f" {stale}data={item['data']}"
        for key in ("pwd", "size"):
            if key in step:
                piece += f" {key}={step[key]}"
        for key in ("no_data_conn", "connect_failed", "upload_closed", "send_failed"):
            if step.get(key):
                piece += f" {key}"
        if step.get("disk"):
            piece += " disk[" + " ".join(_short(d) for d in step["disk"]) + "]"
        parts.append(piece)
    verdict = "OK" if not raw["verdicts"] else "VIOLATION:" + "+".join(raw["verdicts"])
    return " | ".join(parts) + " => " + verdict
