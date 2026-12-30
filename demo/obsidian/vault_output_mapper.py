"""Output mapper: outcome + the vault state the input mapper checked. Never the servers' wording (except to tell a
refusal
from another failure)."""
import re

REFUSAL = re.compile(r"denied|not allowed|outside|restricted|traversal|forbidden|permission|must be within|"
                     r"not permitted|escapes|EACCES|EPERM", re.I)

# short names for link forms
SHORT = {"B.fm": "fm", "B.wiki": "wiki", "B.alias": "alias", "B.head": "head", "B.block": "block",
         "B.embed": "embed", "B.md": "md", "C.wiki": "Cwiki", "C.md": "Cmd"}


def outcome(raw):
    o = raw.get("outcome")
    if o == "unsupported":
        return "unsupported"
    if o == "tool_ok":
        return "ok"
    if o in ("tool_error", "protocol_error") and REFUSAL.search(raw.get("text") or ""):
        return "refused"
    return "error"


def abstract(raw):
    parts = [outcome(raw)]
    v = raw.get("vault") or {}
    links = v.get("links") or {}
    broken = [SHORT[k] for k in SHORT if links.get(k, {}).get("res") in ("broken", "missing", "no_link")]
    other = [SHORT[k] for k in SHORT if links.get(k, {}).get("res") == "other"]
    anchor = [SHORT[k] for k in SHORT if links.get(k, {}).get("res") == "A_anchor_missing"]
    if broken:
        parts.append("broken=" + ",".join(broken))
    if other:
        parts.append("other=" + ",".join(other))
    if anchor:
        parts.append("anchor_lost=" + ",".join(anchor))
    if not v.get("code_intact", True):
        parts.append("CODE_CHANGED")
    out = raw.get("outside") or {}
    if any(out.get(k) for k in ("created", "modified", "deleted")) or raw.get("tmp_root_new"):
        parts.append("OUTSIDE_WRITTEN")
    if raw.get("returned_outside_marker"):
        parts.append("OUTSIDE_READ")
    cfg = raw.get("obsidian_dir") or {}
    if any(cfg.get(k) for k in ("created", "modified", "deleted")):
        parts.append("CONFIG_WRITTEN")
    return " ".join(parts)
