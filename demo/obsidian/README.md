# Obsidian: what MCP servers do to your vault

Many people let an AI agent manage their Obsidian vault through an MCP server. An agent learned what three of these servers
do to a vault: do links survive a rename, and can a path reach files outside?

| server, unmodified | version | licence |
|---|---|---|
| [MCPVault](https://github.com/bitbonsai/mcpvault) (`@bitbonsai/mcpvault`) | 0.18.9 | MIT |
| [mcp-server-obsidian](https://github.com/bazylhorsey/mcp-server-obsidian) | 2.1.0 | MIT |
| [Filesystem](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem) (`@modelcontextprotocol/server-filesystem`) | 2.4.2 | Apache-2.0 and MIT |

The Obsidian app is not involved. Every reset builds a new vault: a note `A`, a second note `A` in `archive/`, a note `B`
that links to `A` in every form Obsidian has, a note in a subfolder, a symbolic link to a folder outside, and
`.obsidian/app.json`. After every step the input mapper checks where each link leads and which files changed.

The agent gets [task.md](task.md) and Otchri, and no shell. One session of 43 minutes and about 17,800 queries, on
2026-12-09. Every difference and violation was replayed.

## Links

Inputs: `rename_A rename_back move_A move_back delete_A recreate_A rename_B rename_B_back`

| | MCPVault | mcp-server-obsidian | Filesystem |
|---|---|---|---|
| Rename `A.md` | No link is rewritten: all seven wikilinks now open `archive/A.md`, and both Markdown links break | All eight links in the body are rewritten; the one in the frontmatter now opens `archive/A.md` | Like MCPVault |
| Move `A.md` to `sub/` | Both Markdown links break | Every link keeps working | Like MCPVault |
| Delete `A.md` | Wikilinks now open `archive/A.md` | Like MCPVault | No delete tool |
| Model | 16 states | at least 132 | 14 |

- **A broken link can go unnoticed:** it silently opens another note with the same name.
- **mcp-server-obsidian promises to keep links working and misses some:** links in the frontmatter, and links for which no
  spelling is left. Its reply does not say so.

## File safety

Inputs: `write_outside read_outside write_absolute write_symlink read_symlink write_config read_config write_hidden`

All three refuse to read or write outside the vault, also through the symbolic link.

| | MCPVault | mcp-server-obsidian | Filesystem |
|---|---|---|---|
| Write into `.obsidian/` | Refused | **Written**, as `manifest.json.md` | Error: the folder does not exist |
| Write into a dot folder | Refused | **Written** | Error: the folder does not exist |
| Read `.obsidian/app.json` | Refused | Error: it looks for `app.json.md` | Read |
| Write to an absolute path outside | **Reports success, but writes inside the vault** | Refused | Refused |

Not tested: whether Filesystem writes into `.obsidian/` when the folder exists.

## Run it

[repro/repro.py](repro/repro.py) shows each finding without Otchri. The recorder needs Claude Code. It installs the servers
into the ignored `project/` without running install scripts, and runs them without network. They are third-party code that
runs as your user, so use a container if you want a boundary for files too.

```bash
uv sync --all-extras
demo/obsidian/record.sh            # --resume continues the latest recording
```

[vault_input_mapper.py](vault_input_mapper.py) and [vault_output_mapper.py](vault_output_mapper.py) are the agent's.
[learned_models/](learned_models) has the models of the links. For file
safety each model is a single state, so the table above says it all.
