# Findings across the demos

Every bug and notable difference the demos found, and whether it was reported upstream. The demos study behaviour from
the outside: the targets are unmodified, and no code of theirs is in this repository. Details, model sizes and
reproductions are in each demo's README. As of 2026-12-24.

## FTP: pyftpdlib, Twisted, ftpserverlib (`demo/ftp/`)

Login, navigation, transfer, identity and data connections learned and compared. The last three bugs need a sequence of
commands.

- **ftpserverlib: STOR empties an existing file when no data connection can be opened, and replies 550.**
  Found by hand. Filed: https://github.com/fclairamb/ftpserverlib/issues/741
- **pyftpdlib: LIST/RETR/STOR without PASV/PORT get 150 and never a final reply; STOR empties the file.** A later
  data connection runs the queued transfer and the 226 lands among other replies. Filed:
  https://github.com/giampaolo/pyftpdlib/issues/699
- **pyftpdlib: QUIT with an idle data connection replies 221 but keeps the control connection open for 300 s**
  (and the per-IP connection slot while the data connection stays open). Filed:
  https://github.com/giampaolo/pyftpdlib/issues/700
- **Twisted: PASS while logged in replies "550 internal server error".** Not filed.
- **ftpserverlib: after a new USER, the previous login keeps working until PASS**, so the session still reads, writes
  and deletes as the old user. Filed: https://github.com/fclairamb/ftpserverlib/issues/745. Fixed in v0.35.1.
- **Twisted: STOR after a finished transfer, without a new PASV or PORT, empties the file and replies 226.** Not filed.
- **pyftpdlib: ABOR replies "225 No transfer to abort", but a queued STOR stays** and the next data connection completes
  it. Not filed; belongs to pyftpdlib issue 699.
- Known, not filed: Twisted's `TYPE A` RETR crashes (twisted/twisted#9555, #8294).

## PostgreSQL and Valkey

Durability, prepared transactions, isolation, privileges and roles; MULTI, WATCH, ACL and persistence. No documented
guarantee is broken.

- Valkey: a repeated WATCH keeps an earlier change, so EXEC aborts although nothing changed since. Fails safe.
- Valkey: a user switched off with `ACL SETUSER u off` keeps working on open connections. Documented.

## Transactions: sqlite3 modes and DuckDB (`demo/transactions/`)

DB-API transaction behaviour of sqlite3's three modes and DuckDB 2.0.1.

- **DuckDB: COMMIT after an error reports success and discards the transaction's writes.** Filed:
  https://github.com/duckdb/duckdb/issues/30180
- **DuckDB: parser and binder errors abort the transaction**, against what #8352 described. Not filed; current
  docs make aborting on every error the default (`ALL_ERRORS_INVALIDATE_TRANSACTION`).
- DuckDB: a cursor has its own autocommitted transaction; `with conn:` closes the connection (a clean block inside
  a transaction loses its write); the connection starts in autocommit, against PEP 249. Not filed.
- sqlite3 `autocommit=False`: one SQL `COMMIT` switches the connection to autocommit while `conn.autocommit` still
  reads `False`. Not filed.
- sqlite3 `autocommit=True`: `commit()`/`rollback()` silently do nothing; `executemany` is not atomic. Documented
  or left open by PEP 249; not filed.

## Obsidian MCP servers (`demo/obsidian/`)

What three MCP servers do to a vault's links and files.

- **mcp-server-obsidian: moving a note doesn't rewrite links in frontmatter properties.** Filed:
  https://github.com/bazylhorsey/mcp-server-obsidian/issues/8
- **mcp-server-obsidian: a link it cannot rewrite is left broken, silently.** Filed:
  https://github.com/bazylhorsey/mcp-server-obsidian/issues/9
- **MCPVault: an absolute path outside the vault is written inside it, and the reply names the outside path.**
  Filed: https://github.com/bitbonsai/mcpvault/issues/311
- mcp-server-obsidian writes into `.obsidian/` and dot folders. Hardening; not filed.
- MCPVault and Filesystem don't rewrite links at all. By design; not filed.

## SSH: AsyncSSH and Paramiko (`demo/ssh/`)

Transport, authentication and connection compared. Nothing filed; none is clearly a bug.

- Paramiko closes the connection on UNIMPLEMENTED during key exchange (RFC 4253 7.1 allows it). Minor.
- AsyncSSH has no limit on failed authentication attempts (Paramiko stops at 10). Hardening.
- Both accept authentication without a prior ssh-userauth service request. Loose message order, no bypass.

## Git: CLI and GitPython (`demo/git_learning/`)

Nothing filed; all three come from GitPython's low-level index API (`index.commit`, `index.add`, `create_head`).

- GitPython commits with nothing staged; cannot stage a deletion with `index.add`; allows a duplicate branch at the
  same commit.

## Web shop (`demo/shop/`)

A local app with two planted bugs; nothing to report upstream.

- Found both planted bugs (an order confirmed without payment; a session that survives logout) and two unplanted
  ones (negative and zero quantities accepted).

## Bootstrapping: Otchri learns Otchri (`demo/bootstrapping/`)

7-state model of Otchri's own lifecycle; every transition replayed. No bugs found.

**Version 0.2.0**, 2026-12-24: eight findings, all fixed: [demo/bootstrapping/v0.2.0/FINDINGS.md](demo/bootstrapping/v0.2.0/FINDINGS.md).

- Failed queries count as behaviour in `probe`, and as "the bug is gone" when a suspected bug is sent again.
- `compare_models` takes different output mappers for different implementations.
- A restart loses `merge_candidates`.

**Version 0.0.1**, 2026-12-17: seven other behaviours, fifteen issues:
[demo/bootstrapping/v0.0.1/FINDINGS.md](demo/bootstrapping/v0.0.1/FINDINGS.md).

- **A candidate no run had shown could be recorded as a finding.** Fixed, as are nine others.
- A batch is not restored after a restart; only the error message changed.
- No bug in running, stopping, killing and restarting jobs, apart from that.

## GIMP: the selection of one image (`demo/gimp/`)

GIMP 2.10.38 (`gimp-console`), models of up to 196 states compared with a reference written from the documentation.

- **`gimp-selection-sharpen` cuts at 55, not at 127 as documented.** Known upstream, so not filed:
  https://gitlab.gnome.org/GNOME/gimp/-/issues/8593 (reported on 2.10.32 and 2.99; its status was not checked). The
  steps of the report, run on 2.10.38 through Script-Fu, give the 223 it names.
- Everything else (replace, add, subtract, intersect, invert, grow, shrink, border) agrees with the reference.

## cat, Emacs, Redis (`demo/cat/`, `demo/emacs/`, `demo/redis/`)

GNU cat 9.4 as a filter (13 models over several flag sets), Emacs 29.4's `C-x` prefix and incremental search, and Redis 7.4.12
transactions in Docker (eight alphabets, up to 45 states, seven compared with a reference). No bug found; every
candidate from the models was replayed on the target and retracted as documented behaviour.

- Emacs: `C-s C-s` on an empty string prints the same as `C-s`, but a following `C-g` does not quit: a
  state that no output shows and that learning found through `C-g`.
