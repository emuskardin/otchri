# Obsidian: what MCP servers do to your vault

Many people now let an AI agent manage their Obsidian vault through an MCP server. An agent learns what three of
those servers do to a vault, and checks two things a vault owner cares about: do links survive a rename (and keep
pointing to the right note), and can a path reach files outside the vault?

## Setup

The agent gets [task.md](task.md) and the otchri MCP server, nothing else: no shell, so every query goes through
otchri. Its adapter is itself an MCP client: it starts one of three servers on a fresh vault and calls its tools.

| server | version | licence | notes |
|---|---|---|---|
| [MCPVault](https://github.com/bitbonsai/mcpvault) (`@bitbonsai/mcpvault`) | 0.18.9 | MIT | the most widely used |
| [mcp-server-obsidian](https://github.com/bazylhorsey/mcp-server-obsidian) | 2.1.0 | MIT | rewrites links on a move |
| [Filesystem](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem) (`@modelcontextprotocol/server-filesystem`) | 2.4.2 | Apache-2.0 and MIT | the official, generic one |

All three work on the vault folder directly; the Obsidian app is not involved. Every reset builds a new vault in a
temporary directory: a note `A` (with a heading and a block id), a second note named `A` in `archive/`, a note `B`
that links to `A` in every form Obsidian has (plain, alias, heading, block, embed, Markdown link, a link in the
frontmatter, and `[[A]]` in a code block that must stay as written), a note in a subfolder that links to `A`, a
symbolic link to a folder outside the vault, and `.obsidian/app.json`. After every step the adapter checks the
vault itself: where each link leads, whether anything outside the vault was read or written, and whether
`.obsidian/` changed.

| feature | inputs |
|---|---|
| links | rename_A, rename_back, move_A, move_back, delete_A, recreate_A, rename_B, rename_B_back |
| safety | write_outside, read_outside, write_absolute, write_symlink, read_symlink, write_config, read_config, write_hidden |

To reproduce (needs Claude Code; `uv sync --all-extras` brings Node.js):

```bash
uv sync --all-extras
demo/obsidian/record.sh
```

The recorder installs the npm servers into `demo/obsidian/project/servers` without running install scripts.
Each recording gets its own directory under `demo/obsidian/project/` and shares that server installation.

Use `demo/obsidian/record.sh --resume` to continue the latest recording, or pass its printed path after
`--resume` to select an earlier one. The agent reuses its files and stored Otchri queries. Each continuation gets
its own transcript.

**The servers run without network access.** `record.sh` starts the otchri MCP server with `unshare -rn`, in its
own network namespace that has nothing but a loopback interface (so `localhost` works, and nothing else). The agent's adapter and the servers it starts
are otchri's child processes, so none of them can reach the network, whatever code the agent writes; the adapter
also checks `/proc/PID/net/dev` of each server before using it. `record.sh` stops if the system does not allow
this. The network is used only to install the servers and
Node.js, and by Claude Code itself, which sends what the agent reads (here, the generated test vault) to
Anthropic's API. Every file the servers touch is in temporary directories. They are still third-party code
running as your user, so if you want a hard boundary for the file system too, run the demo in a container or VM.

## What is in this folder

The task, the script that runs it, this README, and the learned models in `learned_models/`. The session
itself is not committed: the agent's adapter and mapper, Otchri's trace store and the transcript go to an ignored
`project/run-*/` directory. Your agent writes its own code, so the
adapter, query counts and even model sizes can differ; the findings below are what to compare against.

## Findings

From a run on 2026-12-09: 43 minutes, about 17,800 queries. The agent replayed every difference and property
violation below on the real servers, and each one reproduced. The three that matter most for safety are also
confirmed in the servers' source code (noted below).

**Links.** The test vault has a second note called `A`, in `archive/`, so a link the server fails to update does
not break: it silently opens the other note.

| | MCPVault | mcp-server-obsidian | Filesystem |
|---|---|---|---|
| Rename `A.md` | No link is rewritten: all seven wikilinks now open `archive/A.md`, and both Markdown links break | All eight body links are rewritten; the frontmatter link `related: "[[A]]"` is not, so it now opens `archive/A.md` | Like MCPVault |
| Move `A.md` to `sub/` | Both Markdown links break; wikilinks still find A by name | Every link keeps working | Like MCPVault |
| Delete `A.md` | Wikilinks now open `archive/A.md` | Like MCPVault | No delete tool |
| Model | 16 states | 132 states | 14 states |

- **mcp-server-obsidian is the only server that promises to keep links working, and it misses some.** Its link
  rewriter edits only the note body, so frontmatter links (the ones tools like Dataview read) are never updated;
  this is in its source (`rewriteLinks` in `utils/rename.js` splits off the frontmatter first). And a link it cannot
  rewrite is left pointing at nothing, without a word in the reply: after rename A, recreate it, move it, rename it
  back, `C.md`'s `[[A2]]` names no note, because no spelling of the root `A.md` reaches it from `sub/`, where another
  `A.md` now is.
- The run also reported `sub/C.md`'s `[up](A.md)` as broken after moving A to `sub/` and back. That is not a bug:
  the task resolved Markdown links strictly by path, but the server, like Obsidian, falls back to the file name, and
  by that rule the link still reaches A.
- **MCPVault and Filesystem don't rewrite links at all**, so every rename or move risks broken links, or the silent
  redirection when two notes share a name.
- Nothing ever changed the `[[A]]` inside a code block.
- mcp-server-obsidian's model is large because its rewritten links take many forms, and it was still growing
  slightly near the end, so take 132 states as a lower bound.

**File safety.** Each input is one write or read; all three servers refuse to write or read outside the vault,
directly or through the `escape` symlink.

| | MCPVault | mcp-server-obsidian | Filesystem |
|---|---|---|---|
| Write into `.obsidian/` | Refused | **Written**, as `.obsidian/plugins/demo/manifest.json.md` | Error: the folder does not exist |
| Write into a dot folder | Refused | **Written**, `.hidden/note.md` | Error: the folder does not exist |
| Read `.obsidian/app.json` | Refused | Error: it looks for `app.json.md` | Read |
| Write to an absolute path outside the vault | **Reports success, but writes `tmp/…/outside/y.md` inside the vault** | Refused | Refused |

- **mcp-server-obsidian writes into the vault's configuration folder and dot folders.** It adds `.md` to every note
  path (`ensureExtension` in `utils/paths.js`), so it cannot overwrite a real `.json` config, but it can create files
  and folders under `.obsidian/plugins/`.
- **MCPVault's reply for an absolute path is misleading.** It strips the leading `/` (`normalizePath` in
  `filesystem.js`), so `/tmp/…/outside/y.md` becomes a folder tree inside the vault while the tool reports writing
  the outside path. Not an escape, but clutter and a false message.
- **Filesystem keeps out of `.obsidian/` only by accident:** the write failed because the folder did not exist. An
  agent that creates the folder first could write there; this run did not test that.
- `repro/` reproduces each of these in a few tool calls, without otchri, and says how to report and fix them
  upstream.
- Each server is used with its default settings, except that mcp-server-obsidian's `create_note` is called with
  `overwrite: true`, so it overwrites like the other servers' write tools do.
