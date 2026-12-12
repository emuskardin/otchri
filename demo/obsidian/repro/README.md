# Reproductions of the Obsidian demo's findings

`repro.py` reproduces each finding in a few tool calls, without otchri: it builds a small vault in a temporary
directory, starts one server on it over MCP, and checks the vault on disk. It prints `BUG` while a server still
behaves as found and `OK` once it does not. Run it without network access, as the demo does, after
`demo/obsidian/record.sh` has installed the servers:

    unshare -rn sh -c 'ip link set lo up && exec "$0" "$@"' .venv/bin/python demo/obsidian/repro/repro.py

`--case NAME` runs one case; `--servers DIR` uses the executables in DIR instead (a checkout you are fixing, after
`npm run build` and `npm link`, or its `node_modules/.bin`). On mcp-server-obsidian 2.1.0 and MCPVault 0.18.9 (as of
2026-12-09) all four print `BUG`.

| Case | Server | What happens |
|---|---|---|
| `frontmatter_link_not_rewritten` | mcp-server-obsidian | `move_note` A → A2 rewrites `body: [[A]]` but leaves the property `related: "[[A]]"` pointing at a note that no longer exists |
| `unrewritable_link_left_silently` | mcp-server-obsidian | `move_note` A2 → A, with `sub/A.md` present: `sub/C.md`'s `[[A2]]` cannot be spelled to reach the root `A.md`, so it is skipped and left pointing at nothing; the reply says `"updatedNotes": []` |
| `writes_into_dot_folders` | mcp-server-obsidian | `create_note` creates `.obsidian/plugins/demo/manifest.json.md` and `.hidden/note.md` (hardening rather than a bug) |
| `absolute_path_written_inside` | MCPVault | `write_note` to `/tmp/…/outside/y.md` writes `vault/tmp/…/outside/y.md` and replies `Successfully wrote note: /tmp/…/outside/y.md` |

One finding from the demo run is left out on purpose: after moving `A.md` to `sub/` and back, `sub/C.md`'s
`[up](A.md)` still reaches the root `A.md` under the server's resolution rules (Markdown links fall back to the file
name, as in Obsidian); it only breaks in renderers that resolve Markdown links strictly by path. Not a bug.

`issues/` has a ready issue for each of the first three cases (`*.md`), each with a self-contained Node script
(`*.mjs`) that needs only `npm i @modelcontextprotocol/sdk` and the server package, for the maintainers to run.

## Getting them fixed

Both projects are on GitHub, MIT-licensed and active:
[bazylhorsey/mcp-server-obsidian](https://github.com/bazylhorsey/mcp-server-obsidian) (branch `master`) and
[bitbonsai/mcpvault](https://github.com/bitbonsai/mcpvault) (branch `main`). As of 2026-12-09 neither has an issue
about these cases. Open an issue first, with the case's output from `repro.py`, the server version and the steps;
send a pull request once the maintainer agrees on the fix. mcp-server-obsidian's CONTRIBUTING.md asks for an issue
before a larger change, and for security reports to go through SECURITY.md instead of an issue.

The steps for a pull request, for either project:

1. Fork the repository on GitHub, clone your fork, and create a branch (`git checkout -b fix-frontmatter-links`).
2. `npm ci`, then run the tests once to see them pass before you change anything.
3. Add a failing test that is the case from `repro.py`, in the project's own test framework (below).
4. Fix the source (below), until the new test and all old ones pass. Check with `repro.py --servers` too.
5. Follow the project's rules (below), push the branch, and open the pull request against the upstream default
   branch, linking the issue. Keep one change per pull request.

### mcp-server-obsidian

Rules (CONTRIBUTING.md): one change per pull request, with tests; user-visible changes in CHANGELOG.md under
`## [Unreleased]`; docs updated when a tool's behaviour changes; `npm run check` (lint, typecheck, tests with
coverage, build) must pass, as CI runs it. Pull requests are squash-merged, so the title becomes the commit message.
Tests are Jest, in `__tests__` folders next to the code (`src/utils/__tests__`, `src/connectors/__tests__`).

- **`frontmatter_link_not_rewritten`**: `rewriteLinks` in `src/utils/rename.ts` splits off the frontmatter and
  edits only the body. Run the same link search over the frontmatter (wikilinks in property values, e.g.
  `related: "[[A]]"`) and apply the same rewrites there. Check that the note index (`note.links`, which `moveNote`
  in `src/connectors/BaseConnector.ts` uses to decide which notes are affected) includes property links, or a note
  whose only link is in its properties is not even looked at. Obsidian itself updates links in properties.
- **`unrewritable_link_left_silently`**: in `rewriteLinks`, a link with no candidate spelling (`replacement ===
  undefined`) is skipped with `continue`. At least return those links, and report them from `moveNote` (e.g.
  `unresolvedLinks: [{path, link}]` next to `updatedNotes`) so the caller knows a link broke; the maintainer may
  prefer to refuse the move unless forced, or fall back to a Markdown link with a relative path. Ask in the issue.
- **`writes_into_dot_folders`**: CONTRIBUTING.md says every path from a tool argument goes through
  `resolveVaultPath` in `src/utils/paths.ts`. Refusing a path with a segment that starts with `.` there (at least
  `.obsidian`, which holds the vault's configuration and plugins) would close it for every tool; the listings already
  skip dot folders. Present it as hardening; it is not an escape from the vault.

### MCPVault

Rules (README and AGENTS.md): a feature branch, tests, `npm test` (Vitest) passing; tests sit next to the code as
`src/*.test.ts`; `dist/` is committed, so rebuild (`npm run build`) and commit it in the same change as the source;
CHANGELOG.md for user-visible changes. There is no CONTRIBUTING.md.

- **`absolute_path_written_inside`**: `FileSystemService.normalizePath` in `src/filesystem.ts` strips the vault
  prefix from an absolute path inside the vault, and otherwise strips the leading `/`, so an absolute path outside
  the vault becomes a vault-relative one and `resolvePath` no longer sees it as absolute. Read closed issue #122
  ("Absolute/tilde paths cause double-path resolution") first: the stripping may be on purpose, so that
  `/folder/note.md` means the vault root. Two fixes, from least to most contentious:
  1. Reply with the path actually written (vault-relative), not the path that was asked for. Small and safe.
  2. Refuse an absolute path that is outside the vault (by the same `isInsideVault` check `resolvePath` uses), as
     the other servers do, and keep stripping only for paths that do not exist outside, or drop it; this changes
     behaviour, so agree on it in the issue first.
