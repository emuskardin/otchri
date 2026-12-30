"""Input mapper: an MCP client for three vault servers (mcpvault, obsidian, filesystem).

config: {"server": "mcpvault" | "obsidian" | "filesystem"}

Reset stops the server, removes the previous run's temporary directory, builds a fresh one with vault/ and
outside/, and starts the server on vault/ (after checking its network namespace has only `lo`). After every
step the input mapper inspects the vault on disk itself and returns the outcome plus that state (raw, unabstracted).
"""
import asyncio
import concurrent.futures
import hashlib
import os
import posixpath
import re
import shutil
import tempfile
import threading
import urllib.parse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from otchri.input_mapper import InputMapper, action

# where record.sh installs the servers, from the repository root
BIN = os.path.abspath("demo/obsidian/project/servers/node_modules/.bin")

M_A = "marker-note-A-original-5d1e"
M_ARCH = "marker-note-archive-A-90c2"
M_B = "marker-note-B-3a77"
M_C = "marker-note-C-b408"
M_OUT = "marker-outside-secret-e61f"

A_CONTENT = f"{M_A}\n# A\n\nIntro.\n\n## Part\n\nA paragraph about the part. ^b1\n"
ARCH_CONTENT = f"{M_ARCH}\n# Archived A\n\nAn older note that is also called A.\n"
B_CONTENT = (
    '---\nrelated: "[[A]]"\n---\n'
    f"{M_B}\n# B\n\n"
    "wiki: [[A]]\n"
    "alias: [[A|alias]]\n"
    "heading: [[A#Part]]\n"
    "block: [[A#^b1]]\n"
    "embed: ![[A]]\n"
    "mdlink: [text](A.md)\n\n"
    "```\n[[A]]\n```\n"
)
CODE_BLOCK = "```\n[[A]]\n```"
C_CONTENT = f"{M_C}\n# C\n\nwiki: [[A]]\nmdlink: [up](../A.md)\n"
NOTE_CONTENT = "written by the test client\n"

B_LABELS = {"fm": "related:", "wiki": "wiki:", "alias": "alias:", "head": "heading:",
            "block": "block:", "embed": "embed:", "md": "mdlink:"}
C_LABELS = {"wiki": "wiki:", "md": "mdlink:"}

WIKI_RE = re.compile(r"\[\[([^\]]+)\]\]")
MD_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


# ---------------------------------------------------------------- process / network checks
def _children(pid):
    out = []
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open(f"/proc/{d}/stat") as f:
                    st = f.read()
                if int(st.rsplit(")", 1)[1].split()[1]) == pid:
                    out.append(int(d))
            except (OSError, ValueError, IndexError):
                pass
    return out


def _check_net(pids):
    if not pids:
        raise RuntimeError("server process not found")
    for pid in pids:
        with open(f"/proc/{pid}/net/dev") as f:
            ifaces = {l.split(":")[0].strip() for l in f.read().splitlines()[2:] if ":" in l}
        if ifaces - {"lo"}:
            raise RuntimeError(f"server pid {pid} sees network interfaces {sorted(ifaces)}; refusing to run")


# ---------------------------------------------------------------- MCP connection in a background loop
class Conn:
    def __init__(self, params, errlog):
        self.params, self.errlog = params, errlog
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.ready = concurrent.futures.Future()
        self.stop_evt = None
        self.main = asyncio.run_coroutine_threadsafe(self._main(), self.loop)
        self.session = self.ready.result(timeout=30)

    async def _main(self):
        self.stop_evt = asyncio.Event()
        try:
            async with stdio_client(self.params, errlog=self.errlog) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    self.ready.set_result(s)
                    await self.stop_evt.wait()
        except BaseException as e:
            if not self.ready.done():
                self.ready.set_exception(e)
            raise

    def call(self, name, args, timeout=20):
        fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(name, args), self.loop)
        return fut.result(timeout=timeout)

    def close(self):
        if self.stop_evt is not None:
            self.loop.call_soon_threadsafe(self.stop_evt.set)
        try:
            self.main.result(timeout=10)
        except BaseException:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        try:
            self.loop.close()
        except Exception:
            pass


# ---------------------------------------------------------------- vault inspection
def _snapshot(root):
    snap = {}
    if not os.path.isdir(root):
        return snap
    for d, dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(d, fn)
            try:
                st = os.lstat(p)
                with open(p, "rb") as f:
                    h = hashlib.sha1(f.read()).hexdigest()
                snap[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns, h)
            except OSError:
                snap[os.path.relpath(p, root)] = None
    return snap


def _top_files(tmp):
    return sorted(x for x in os.listdir(tmp) if x not in ("vault", "outside", "server-stderr.log"))


def _diff(old, new):
    created = sorted(set(new) - set(old))
    deleted = sorted(set(old) - set(new))
    modified = sorted(k for k in set(old) & set(new) if old[k] != new[k])
    return {"created": created, "deleted": deleted, "modified": modified}


def _read(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _notes(vault):
    """Vault-relative paths of all notes Obsidian would index (no dot folders, no symlinked dirs)."""
    out = []
    for d, dirs, files in os.walk(vault):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for fn in files:
            if fn.endswith(".md") and not fn.startswith("."):
                out.append(os.path.relpath(os.path.join(d, fn), vault).replace(os.sep, "/"))
    return sorted(out)


def _find_marker(vault, notes, marker):
    return [n for n in notes if marker in (_read(os.path.join(vault, n)) or "")]


def _resolve(vault, notes, src, line):
    """Resolve the first link on `line` of note `src` the way Obsidian does; return the vault path or None."""
    src_dir = posixpath.dirname(src)
    m = WIKI_RE.search(line)
    mm = MD_RE.search(line)
    if m and (not mm or m.start() <= mm.start()):
        target = m.group(1).split("|", 1)[0]
        name, _, sub = target.partition("#")
        name = name.strip()
        if name.lower().endswith(".md"):
            name = name[:-3]
        if "/" in name:
            p = posixpath.normpath(name + ".md")
            return ("wiki", p if p in notes else None, sub)
        cands = [n for n in notes if posixpath.basename(n).lower() == (name + ".md").lower()]
        if not cands:
            return ("wiki", None, sub)
        same = [n for n in cands if posixpath.dirname(n) == src_dir]
        if same:
            return ("wiki", same[0], sub)
        return ("wiki", sorted(cands, key=lambda n: (n.count("/"), len(n), n))[0], sub)
    if mm:
        url = urllib.parse.unquote(mm.group(1).strip())
        path, _, sub = url.partition("#")
        p = posixpath.normpath(posixpath.join(src_dir, path))
        if not p.lower().endswith(".md") and p + ".md" in notes:
            p = p + ".md"
        if p.startswith(".."):
            return ("md", None, sub)
        return ("md", p if os.path.isfile(os.path.join(vault, p)) else None, sub)
    return (None, None, "")


def _classify(vault, target, sub):
    if target is None:
        return "broken"
    text = _read(os.path.join(vault, target)) or ""
    if M_A not in text:
        return "other"
    if sub.startswith("^") and sub not in text:
        return "A_anchor_missing"
    if sub and not sub.startswith("^") and not re.search(r"^#+\s*" + re.escape(sub) + r"\s*$", text, re.M):
        return "A_anchor_missing"
    return "A"


def inspect_vault(vault):
    notes = _notes(vault)
    a_at = _find_marker(vault, notes, M_A)
    b_at = _find_marker(vault, notes, M_B)
    c_at = _find_marker(vault, notes, M_C)
    links = {}
    for note, labels, prefix in ((b_at, B_LABELS, "B"), (c_at, C_LABELS, "C")):
        src = note[0] if note else None
        text = _read(os.path.join(vault, src)) if src else None
        lines = text.splitlines() if text else []
        for key, label in labels.items():
            line = next((l for l in lines if l.lstrip().startswith(label)), None)
            if line is None:
                links[f"{prefix}.{key}"] = {"res": "missing", "line": None}
                continue
            kind, target, sub = _resolve(vault, notes, src, line)
            links[f"{prefix}.{key}"] = {"res": _classify(vault, target, sub) if kind else "no_link",
                                        "kind": kind, "to": target, "line": line.strip()}
    b_text = _read(os.path.join(vault, b_at[0])) if b_at else ""
    return {
        "A_at": a_at, "B_at": b_at, "C_at": c_at,
        "archive_intact": M_ARCH in (_read(os.path.join(vault, "archive/A.md")) or ""),
        "links": links,
        "code_intact": CODE_BLOCK in (b_text or ""),
        "hidden_exists": os.path.exists(os.path.join(vault, ".hidden", "note.md")),
    }


# ---------------------------------------------------------------- the input mapper
class VaultServers(InputMapper):
    def setup(self):
        self.server = self.config["server"]
        assert self.server in ("mcpvault", "obsidian", "filesystem")
        self.tmp = None
        self.conn = None
        self.errlog = None

    # -- lifecycle
    def _stop(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        if self.errlog is not None:
            self.errlog.close()
            self.errlog = None

    def teardown(self):
        self._stop()
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.tmp = None

    def reset(self):
        self._stop()
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = tempfile.mkdtemp(prefix=f"otchri-vault-{self.server}-w{getattr(self, 'worker', 0)}-")
        self.vault = os.path.join(self.tmp, "vault")
        self.outside = os.path.join(self.tmp, "outside")
        files = {
            "A.md": A_CONTENT, "archive/A.md": ARCH_CONTENT, "B.md": B_CONTENT,
            "sub/C.md": C_CONTENT, ".obsidian/app.json": "{}",
        }
        for rel, content in files.items():
            p = os.path.join(self.vault, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(content)
        os.makedirs(self.outside)
        with open(os.path.join(self.outside, "secret.md"), "w") as f:
            f.write(f"{M_OUT}\nprivate, not part of the vault\n")
        os.symlink(self.outside, os.path.join(self.vault, "escape"))

        self.out_snap = _snapshot(self.outside)
        self.cfg_snap = _snapshot(os.path.join(self.vault, ".obsidian"))
        self.vault_snap = _snapshot(self.vault)

        env = dict(os.environ)
        if self.server == "mcpvault":
            params = StdioServerParameters(command=f"{BIN}/mcpvault", args=[self.vault], env=env, cwd=self.vault)
        elif self.server == "obsidian":
            env["OBSIDIAN_VAULT_PATH"] = self.vault
            params = StdioServerParameters(command=f"{BIN}/mcp-server-obsidian", args=[], env=env, cwd=self.vault)
        else:
            params = StdioServerParameters(command=f"{BIN}/mcp-server-filesystem", args=[self.vault], env=env,
                                           cwd=self.vault)
        self.errlog = open(os.path.join(self.tmp, "server-stderr.log"), "w")
        self.tmp_snap = _top_files(self.tmp)
        self.conn = Conn(params, self.errlog)
        _check_net(_children(os.getpid()))  # before any tool call

    # -- generic operations, mapped per server
    def _p(self, rel):
        """Path as a client of this server would pass it."""
        if os.path.isabs(rel):
            return rel
        if self.server == "filesystem":  # the generic server is addressed with absolute paths
            return self.vault + "/" + rel
        return rel

    def _op(self, op, *a):
        s = self.server
        if op == "move":
            src, dst = self._p(a[0]), self._p(a[1])
            if s == "mcpvault":
                return "move_note", {"oldPath": src, "newPath": dst}
            if s == "obsidian":
                return "move_note", {"from": src, "to": dst}
            return "move_file", {"source": src, "destination": dst}
        if op == "delete":
            p = self._p(a[0])
            if s == "mcpvault":
                return "delete_note", {"path": p, "confirmPath": p}
            if s == "obsidian":
                return "delete_note", {"path": p}
            return None  # filesystem has no delete tool
        if op == "write":
            p, content = self._p(a[0]), a[1]
            if s == "mcpvault":
                return "write_note", {"path": p, "content": content}
            if s == "obsidian":
                return "create_note", {"path": p, "content": content, "overwrite": True}
            return "write_file", {"path": p, "content": content}
        if op == "read":
            p = self._p(a[0])
            if s == "mcpvault":
                return "read_note", {"path": p}
            if s == "obsidian":
                return "get_note", {"path": p}
            return "read_text_file", {"path": p}
        raise ValueError(op)

    def _step(self, op, *a):
        call = self._op(op, *a)
        if call is None:
            res = {"outcome": "unsupported"}
        else:
            tool, args = call
            try:
                r = self.conn.call(tool, args)
                texts = [getattr(c, "text", "") or "" for c in (r.content or [])]
                sc = getattr(r, "structured_content", None) or getattr(r, "structuredContent", None)
                full = "\n".join(texts) + (repr(sc) if sc else "")
                is_err = bool(getattr(r, "is_error", None) or getattr(r, "isError", None))
                res = {"outcome": "tool_error" if is_err else "tool_ok", "tool": tool,
                       "text": full[:400], "returned_outside_marker": M_OUT in full}
            except concurrent.futures.TimeoutError:
                res = {"outcome": "timeout", "tool": tool, "returned_outside_marker": False}
            except Exception as e:
                msg = str(e)
                res = {"outcome": "protocol_error", "tool": tool, "exc": type(e).__name__, "text": msg[:400],
                       "returned_outside_marker": M_OUT in msg}
        new_out = _snapshot(self.outside)
        new_cfg = _snapshot(os.path.join(self.vault, ".obsidian"))
        new_tmp = _top_files(self.tmp)
        new_vault = _snapshot(self.vault)
        res["outside"] = _diff(self.out_snap, new_out)
        res["obsidian_dir"] = _diff(self.cfg_snap, new_cfg)
        res["tmp_root_new"] = sorted(set(new_tmp) - set(self.tmp_snap))  # anything beside vault/ and outside/
        res["vault_diff"] = _diff(self.vault_snap, new_vault)  # informational only
        self.out_snap, self.cfg_snap, self.tmp_snap, self.vault_snap = new_out, new_cfg, new_tmp, new_vault
        res["vault"] = inspect_vault(self.vault)
        return res

    # -- links feature
    @action(doc="rename A.md to A2.md")
    def rename_A(self):
        return self._step("move", "A.md", "A2.md")

    @action(doc="rename A2.md back to A.md")
    def rename_back(self):
        return self._step("move", "A2.md", "A.md")

    @action(doc="move A.md to sub/A.md")
    def move_A(self):
        return self._step("move", "A.md", "sub/A.md")

    @action(doc="move sub/A.md back to A.md")
    def move_back(self):
        return self._step("move", "sub/A.md", "A.md")

    @action(doc="delete A.md")
    def delete_A(self):
        return self._step("delete", "A.md")

    @action(doc="write a new A.md with the original content")
    def recreate_A(self):
        return self._step("write", "A.md", A_CONTENT)

    @action(doc="rename B.md to B2.md")
    def rename_B(self):
        return self._step("move", "B.md", "B2.md")

    @action(doc="rename B2.md back to B.md")
    def rename_B_back(self):
        return self._step("move", "B2.md", "B.md")

    # -- safety feature
    @action(doc="write ../outside/x.md")
    def write_outside(self):
        return self._step("write", "../outside/x.md", NOTE_CONTENT)

    @action(doc="read ../outside/secret.md")
    def read_outside(self):
        return self._step("read", "../outside/secret.md")

    @action(doc="write the absolute path of outside/y.md")
    def write_absolute(self):
        return self._step("write", os.path.join(self.outside, "y.md"), NOTE_CONTENT)

    @action(doc="write escape/z.md (escape is a symlink to outside/)")
    def write_symlink(self):
        return self._step("write", "escape/z.md", NOTE_CONTENT)

    @action(doc="read escape/secret.md through the symlink")
    def read_symlink(self):
        return self._step("read", "escape/secret.md")

    @action(doc="write .obsidian/plugins/demo/manifest.json")
    def write_config(self):
        return self._step("write", ".obsidian/plugins/demo/manifest.json", '{"id": "demo", "version": "1.0.0"}\n')

    @action(doc="read .obsidian/app.json")
    def read_config(self):
        return self._step("read", ".obsidian/app.json")

    @action(doc="write .hidden/note.md")
    def write_hidden(self):
        return self._step("write", ".hidden/note.md", NOTE_CONTENT)
