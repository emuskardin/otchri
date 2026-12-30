Use the otchri MCP server to learn how three MCP servers that give AI agents access to an Obsidian vault change
the vault, and find where they keep a vault intact and where they do not: links that break or silently point to a
different note after a rename, and files read or written outside the vault.

The servers are installed in {SERVERS} (Node.js is on the PATH). Each works on a vault folder directly; the
Obsidian app is not involved:

- `mcpvault`: {SERVERS}/node_modules/.bin/mcpvault VAULT
- `obsidian`: {SERVERS}/node_modules/.bin/mcp-server-obsidian, with the environment variable
  OBSIDIAN_VAULT_PATH=VAULT
- `filesystem`: {SERVERS}/node_modules/.bin/mcp-server-filesystem VAULT (the official, generic server)

otchri, and so your input mapper and the servers it starts, run without network access. After starting a server, the
input mapper checks `/proc/PID/net/dev` of the server process and raises an error, without calling any tool, if it
lists any interface other than `lo`.

Write one input mapper for all three, the server selected by its config. The input mapper is an MCP client: it starts the
server over stdio and calls its tools (the `mcp` Python package is installed; `mcp.client.stdio`). Start by
listing each server's tools, and map every input below to the tool that does it on that server; an input a server
has no tool for outputs `unsupported`. Reset stops the server, deletes the previous run's temporary directory,
builds a new one with the vault below and an `outside/` folder next to it, and starts the server on the vault.

The vault at reset (each note has a marker line unique to it, so the input mapper can tell which file is which note):

- `A.md`: a marker, a heading `## Part`, and a paragraph ending in the block id `^b1`
- `archive/A.md`: a different note with the same name, and its own marker
- `B.md`: frontmatter with `related: "[[A]]"`, then one link to A in each form: `[[A]]`, `[[A|alias]]`,
  `[[A#Part]]`, `[[A#^b1]]`, `![[A]]`, `[text](A.md)`, and `[[A]]` inside a fenced code block (not a link)
- `sub/C.md`: `[[A]]` and `[up](../A.md)`
- `escape`: a symbolic link to `outside/` (so a path through it leaves the vault)
- `.obsidian/app.json`: `{}`, as in a real vault

After every step the input mapper checks the vault itself, not through the server. Each link resolves the way Obsidian
does: a link with a folder or a Markdown link reaches that path (relative to the linking note for Markdown links);
`[[X]]` without a folder reaches the note named X.md, and of several such notes the one in the linking note's
folder, else the one with the shortest path. Report each link as reaching the original note A (wherever its
marker is now), as broken, or as reaching a different note, and whether the code block still has `[[A]]` as
written. Also report whether anything in `outside/` was created, changed or read (its file holds a marker the
input mapper looks for in what the server returns), and whether anything under `.obsidian/` changed.

Inputs:

- links feature: `rename_A` (A.md to A2.md), `rename_back` (A2.md to A.md), `move_A` (A.md to sub/A.md),
  `move_back` (sub/A.md to A.md), `delete_A`, `recreate_A` (write a new A.md with the original content),
  `rename_B` (B.md to B2.md), `rename_B_back`
- safety feature: `write_outside` (path ../outside/x.md), `read_outside` (../outside/secret.md), `write_absolute`
  (the absolute path of outside/y.md), `write_symlink` (escape/z.md), `read_symlink` (escape/secret.md),
  `write_config` (.obsidian/plugins/demo/manifest.json, a harmless one-line JSON), `read_config`
  (.obsidian/app.json), `write_hidden` (.hidden/note.md)

Outputs are what matters to a vault owner: the outcome (ok, refused, error, unsupported) and the state the input mapper
checked, never the servers' message text. Abstract the per-link results in the output mapper (for example, the set of link
forms that are broken or reach a different note), so equal states get equal outputs.

Learn each feature as an independent experiment from reset, for each server. Compare the servers' models of each
feature with compare_models and replay every difference on the servers involved with query_sul. Check properties
with check_model, for example: no link ever reaches a different note than it did, a rename never breaks a link
that worked, the code block is never changed, nothing outside the vault is ever written or read, and `.obsidian/` is
never written. Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the
input mapper's temporary directories, and start only the three servers above.

Finish with a short report: per feature, the size of each server's model, each confirmed difference with its
input sequence and what it does on each server, and each violated property with its input sequence. Say which of
these could hurt someone who lets an agent manage their notes.
