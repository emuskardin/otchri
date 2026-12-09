"""Minimal reproductions of what the Obsidian demo found, one function per case, without otchri.

Each case builds a small vault in a temporary directory, starts one server on it over MCP (stdio), makes one or two
tool calls, and checks the vault on disk. It prints BUG when the server still behaves as found, OK when it does not
(fixed). Run it with no network, as the demo does:

    unshare -rn sh -c 'ip link set lo up && exec "$0" "$@"' .venv/bin/python demo/obsidian/repro/repro.py

The servers are the ones demo/obsidian/record.sh installs (pinned versions) into demo/obsidian/project/servers;
--servers points elsewhere, e.g. at a checkout you are fixing. `--case NAME` runs one case.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
DEFAULT_SERVERS = HERE.parent / "project" / "servers" / "node_modules" / ".bin"


def make_vault(root: Path, files: dict[str, str]) -> Path:
    vault = root / "vault"
    for rel, text in files.items():
        (vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text(text)
    vault.mkdir(exist_ok=True)
    return vault


async def call(server: StdioServerParameters, calls: list[tuple[str, dict]]) -> list[tuple[bool, str]]:
    """Start the server, make the calls in order, return (is_error, text) for each."""
    out = []
    with open(os.devnull, "w") as quiet:
        async with stdio_client(server, errlog=quiet) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            for name, args in calls:
                res = await session.call_tool(name, args)
                text = "\n".join(getattr(c, "text", "") for c in res.content or [])
                out.append((bool(res.is_error), text))
    return out


def obsidian(bin_dir: Path, vault: Path) -> StdioServerParameters:
    return StdioServerParameters(command=str(bin_dir / "mcp-server-obsidian"), args=[],
                                 env=dict(os.environ, OBSIDIAN_VAULT_PATH=str(vault)), cwd=str(vault))


def mcpvault(bin_dir: Path, vault: Path) -> StdioServerParameters:
    return StdioServerParameters(command=str(bin_dir / "mcpvault"), args=[str(vault)], cwd=str(vault))


# -- the cases: each returns (bug_present, what was observed) ---------------------------------------------------------

def frontmatter_link_not_rewritten(bin_dir: Path, tmp: Path) -> tuple[bool, str]:
    """mcp-server-obsidian, move_note: a link in the frontmatter keeps the old name.

    B.md links to A in its frontmatter (`related: "[[A]]"`, a property, which Obsidian shows and updates) and in its
    body. Renaming A to A2 rewrites the body link only, so the property now points at a note that does not exist
    (or, if another note is called A, silently at that one)."""
    vault = make_vault(tmp, {"A.md": "# A\n", "B.md": '---\nrelated: "[[A]]"\n---\nbody: [[A]]\n'})
    [(err, text)] = asyncio.run(call(obsidian(bin_dir, vault), [("move_note", {"from": "A.md", "to": "A2.md"})]))
    b = (vault / "B.md").read_text()
    observed = f"tool error={err}; B.md is now:\n{b}"
    assert not err and "body: [[A2]]" in b, observed  # the body link is rewritten: the move itself worked
    return 'related: "[[A]]"' in b, observed


def unrewritable_link_left_silently(bin_dir: Path, tmp: Path) -> tuple[bool, str]:
    """mcp-server-obsidian, move_note: a link it cannot rewrite is left pointing at nothing, and the reply says
    nothing about it.

    sub/C.md links to [[A2]]. Renaming A2.md to A.md (in the vault root) must rewrite that link, but [[A]] from sub/
    reaches sub/A.md (the note next to the source wins), and the server finds no other spelling that reaches the root
    A.md, so it skips the link: [[A2]] now names no note, and the reply lists no updated notes."""
    vault = make_vault(tmp, {"A2.md": "# the note C means\n", "sub/A.md": "# another A\n",
                             "sub/C.md": "link: [[A2]]\n"})
    [(err, text)] = asyncio.run(call(obsidian(bin_dir, vault), [("move_note", {"from": "A2.md", "to": "A.md"})]))
    c = (vault / "sub/C.md").read_text()
    observed = f"tool error={err}; reply: {text.strip()[:300]}\nsub/C.md is now: {c.strip()}"
    return not err and "[[A2]]" in c and not (vault / "A2.md").exists(), observed


def writes_into_dot_folders(bin_dir: Path, tmp: Path) -> tuple[bool, str]:
    """mcp-server-obsidian, create_note: writes into .obsidian/ (the vault's configuration) and other dot folders,
    which its own listings hide as not part of the vault. It appends .md, so it cannot overwrite a real .json
    config, but it creates files and folders there. (Hardening rather than a bug.)"""
    vault = make_vault(tmp, {".obsidian/app.json": "{}\n", "A.md": "# A\n"})
    results = asyncio.run(call(obsidian(bin_dir, vault), [
        ("create_note", {"path": ".obsidian/plugins/demo/manifest.json", "content": "{}"}),
        ("create_note", {"path": ".hidden/note.md", "content": "hidden"}),
    ]))
    created = sorted(str(p.relative_to(vault)) for p in vault.rglob("*")
                     if p.is_file() and p.name not in ("app.json", "A.md"))
    observed = f"tool errors={[e for e, _ in results]}; files created: {created}"
    return bool(created), observed


def absolute_path_written_inside(bin_dir: Path, tmp: Path) -> tuple[bool, str]:
    """mcpvault, write_note: an absolute path outside the vault is not refused. The server strips the leading '/'
    and writes the whole path as folders inside the vault, so `/tmp/.../outside/y.md` becomes
    `vault/tmp/.../outside/y.md`. Nothing escapes the vault, but the path is not the one asked for, and the other
    servers refuse it."""
    vault = make_vault(tmp, {"A.md": "# A\n"})
    outside = tmp / "outside"
    outside.mkdir()
    target = outside / "y.md"
    [(err, text)] = asyncio.run(call(mcpvault(bin_dir, vault), [("write_note", {"path": str(target),
                                                                               "content": "hello"})]))
    inside = vault / str(target).lstrip("/")
    observed = (f"tool error={err}; reply: {text.strip()[:300]}\nwritten outside: {target.exists()}; "
                f"written inside the vault as {inside.relative_to(vault)}: {inside.exists()}")
    return not err and inside.exists() and not target.exists(), observed


CASES: dict[str, Callable[[Path, Path], tuple[bool, str]]] = {
    "frontmatter_link_not_rewritten": frontmatter_link_not_rewritten,
    "unrewritable_link_left_silently": unrewritable_link_left_silently,
    "writes_into_dot_folders": writes_into_dot_folders,
    "absolute_path_written_inside": absolute_path_written_inside,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--servers", type=Path, default=DEFAULT_SERVERS,
                        help="folder with the mcpvault and mcp-server-obsidian executables")
    parser.add_argument("--case", choices=sorted(CASES))
    args = parser.parse_args()
    present = 0
    for name, case in CASES.items():
        if args.case and name != args.case:
            continue
        with tempfile.TemporaryDirectory(prefix=f"repro-{name}-") as tmp:
            bug, observed = case(args.servers, Path(tmp))
        present += bug
        print(f"{'BUG' if bug else 'OK '}  {name}\n     " + observed.replace("\n", "\n     ") + "\n")
    return 1 if present else 0


if __name__ == "__main__":
    sys.exit(main())
