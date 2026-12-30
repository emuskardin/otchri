# Findings across the demos

Every bug and notable difference the demos found, and whether it was reported upstream. The demos study behaviour from
the outside: the targets are unmodified, and no code of theirs is in this repository. Details, model sizes and
reproductions are in each demo's README. As of 2026-12-30.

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

## curl: HTTP/1.1 and HTTP/2 client (`demo/curl/`)

curl 8.5.0 (`nghttp2/1.59.0`), eight models across redirects and authentication, cookies, HSTS, and HTTP/2 framing,
retries and `h2c` upgrade, plus header fuzzing from learned states. Re-checked against `curl 8.25.0-DEV`: eleven
unreported bugs still reproduce, one is known intentional behaviour, and four are already fixed.

- **Cookies: asymmetric bypass of RFC 6265bis "Leave Secure Cookies Alone".** When a subpath `Secure` cookie
  (`Path=/p; Secure`) is set over HTTPS, plain HTTP can still inject a cookie of the same name with `Domain=a.example;
  Path=/` or host-only `Path=/`, so subsequent HTTPS requests to `/p` send both cookies. Not filed.
- **Redirects: `-L -e "...;auto"` leaks an `https://` `Referer` over plain HTTP on downgrade redirects**
  (RFC 9110 §10.1.3). Not filed.
- **`--anyauth`: silently downgrades from Digest to Basic** when a `401 Digest` challenge is followed by `401 Basic`.
  Not filed.
- **`--anyauth`: forgets a failed Basic attempt after a Digest challenge.** `401 Basic` → `401 Digest` → `401 Basic`
  retries Basic a second time, whereas `401 Digest` → `401 Basic` → `401 Digest` stops. Not filed.
- **`--anyauth`: retries `401 Digest stale=true` repeatedly on an unchanged nonce** until `--max-redirs` trips with
  `CURLE_TOO_MANY_REDIRECTS` (50 retries by default, even without `-L`; unbounded with `--max-redirs -1`). Not filed.
- **HTTP/2: hangs indefinitely after sending `GOAWAY` on connection errors** (`DATA` before `HEADERS`, 4-byte `PING`,
  `WINDOW_UPDATE(0)` on stream 0, unexpected `CONTINUATION`; in 8.5.0 also `PUSH_PROMISE` and `SETTINGS` on stream 1)
  without closing the TCP connection (RFC 9113 §5.4.1). Not filed.
- **HTTP/2: silently retries a non-idempotent `POST` over HTTP/1.1 on `RST_STREAM(HTTP_1_1_REQUIRED)` after `200`
  `HEADERS` were received** (RFC 9113 §8.7). Not filed.
- **HTTP/2 (`h2c`): `curl --http2` ignores the `Upgrade` header value on `101 Switching Protocols`** (`Upgrade: foo`)
  and blindly switches to HTTP/2 (RFC 9110 §15.2.2). Not filed.
- **HSTS: `includeSubDomains=false` and `includeSubDomains=true` activate `includeSubDomains`** instead of ignoring
  the invalid header (RFC 6797 §6.1.2). Not filed.
- **HSTS: `max-age=3600abc` with trailing non-digit characters activates HSTS** instead of being ignored
  (RFC 6797 §6.1.1). Not filed.
- **HTTP/2 (`nghttp2`): response header `te: trailers` is accepted** instead of rejected as malformed (RFC 9113 §8.2.2
  permits `te: trailers` in requests only). Not filed.
- Fixed in 8.25.0-DEV (present in 8.5.0): invalid cookie `Max-Age=3600abc` and `Max-Age=+3600` persisted cookies
  across `-j`; HSTS `unknown="a; includeSubDomains"` activated `includeSubDomains`, and `max-age=+3600` and
  `max-age=3600, max-age=0` activated HSTS.
- Known upstream, not filed: HTTP/2 response header values with leading or trailing ASCII whitespace are accepted for
  interoperability (curl/curl#9448, #9478; nghttp2/nghttp2#1786).
- Underspecified: on a redirect bounce (`A -> B -> A` or `HTTPS -> HTTP -> HTTPS`), `-u` keeps credentials dropped on
  return to `A` while `-H Authorization` re-attaches them (RFC 9110 §15.4).

## Wget: HTTP/1.0, HTTP/1.1 and HTTPS client (`demo/wget/`)

GNU Wget 1.21.4 (`1.21.4-1ubuntu4.6`, OpenSSL), nine models across redirects and authentication, Basic auth scoping,
HTTPS downgrade, resume (`-c`) and timestamping (`-N`), cookies, HSTS, and HTTP/1.0 vs HTTP/1.1 framing. Re-checked
against GNU Wget 1.25.0 (GnuTLS) and GNU Wget2 2.3.0 (GnuTLS): all 18 confirmed bugs still reproduce on 1.25.0, and 8
of the 18 also affect Wget2 2.3.0 (10 are fixed in Wget2).

- **Redirects / auth: Basic auth cache keys only on hostname**, leaking `Authorization: Basic` on redirects across
  scheme (HTTPS → plain HTTP in cleartext), port on the same host, and sibling paths outside the challenged directory
  (`/private/` → `/public/`) (RFC 9110 §11.3, §15.4; RFC 6454; RFC 7617 §2.2). Fixed in Wget2 2.3.0. Not filed.
- **Redirects / auth: `--auth-no-challenge` leaks `Authorization: Basic` across arbitrary hosts** (`127.0.0.1` →
  `127.0.0.2`) on `3xx` redirects (RFC 9110 §11.6.2, §15.4). Also affects Wget2 2.3.0. Not filed.
- **Redirects: `--referer=https://...` leaks the `https://` `Referer` header over plain HTTP** on HTTPS → HTTP
  downgrade redirects (RFC 9110 §10.1.3). Also affects Wget2 2.3.0. Not filed.
- **Auth: preemptive Basic auth persists after a `401 Digest` rejection.** After Host A rejects preemptive Basic with
  `401 Digest`, Wget retries with Digest but never evicts Host A from its Basic cache, re-sending Basic on the next
  redirect (RFC 7617 §2.2). Fixed in Wget2 2.3.0. Not filed.
- **Resume (`-c`): fails to overwrite on `200 OK`, silently corrupting the file.** With a 5-byte local file (`AAAAA`),
  when a server ignores `Range` and replies `200 OK` with 10 bytes (`BBBBB22222`), `wget -c` skips the first 5 bytes
  of the `200 OK` body and appends the tail (`AAAAA22222`), exiting `0`, against `man wget` and RFC 9110 §14.2. Wget2
  2.3.0 does not splice, but still exits `0` keeping `AAAAA` untouched instead of overwriting. Not filed.
- **Timestamping (`-N`): leaves a truncated download with a fresh mtime**, so retrying `wget -N` sends
  `If-Modified-Since >= Last-Modified`, receives `304 Not Modified`, and exits `0` with the truncated file
  (RFC 9110 §13.1.3). Fixed in Wget2 2.3.0 (removes truncated file on exit `7`). Not filed.
- **Resume + timestamping (`-c -N`): sends `If-Modified-Since` alongside `Range`** instead of `If-Range`
  (RFC 9110 §13.1.5, §13.2.2), so RFC-compliant servers return `304 Not Modified` and Wget exits `0` without resuming
  a pre-existing partial file. Fixed in Wget2 2.3.0. Not filed.
- **Cookies: `Path=/a` leaks to sibling path `/ab`** due to a raw prefix match without a `/` boundary check
  (RFC 6265 §5.1.4). Fixed in Wget2 2.3.0. Not filed.
- **Cookies: past `Expires` overrides positive `Max-Age`.** `Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=3600`
  refuses to store the new cookie and deletes an existing cookie of that name (RFC 6265 §5.3). Wget2 2.3.0 keeps the
  stale cookie instead of storing the new value. Not filed.
- **Cookies: relative `Path` attribute (`Path=other`) drops the cookie** instead of falling back to default-path
  (RFC 6265 §5.2.4). Fixed in Wget2 2.3.0. Not filed.
- **HSTS: stores HSTS policy from an untrusted TLS certificate under `--no-check-certificate`** (RFC 6797 §8.1, §8.4).
  Also affects Wget2 2.3.0. Not filed.
- **HSTS: fails to upgrade other ports on the same Known HSTS Host** because entries are keyed on `(hostname, port)`
  rather than hostname alone (RFC 6797 §8.2, §8.3). Fixed in Wget2 2.3.0. Not filed.
- **HSTS: `Strict-Transport-Security: max-age=0` fails to clear an existing HSTS policy**, even across distinct
  seconds; subsequent `http://` requests remain upgraded to HTTPS (RFC 6797 §6.1.1, §8.1). Fixed in Wget2 2.3.0. Not
  filed.
- **HSTS: policy updates within the same wall-clock second are silently dropped** (nondeterministic, 1-second
  `time_t` timestamp comparison; RFC 6797 §8.1). Fixed in Wget2 2.3.0. Not filed.
- **HSTS: invalid duplicate `max-age` directive (`max-age=3600; max-age=7200`) is accepted** instead of ignored
  (RFC 6797 §6.1). Also affects Wget2 2.3.0. Not filed.
- **HTTP/1.x framing: conflicting duplicate `Content-Length` headers (`3` and `5`) are silently accepted** with exit
  `0` instead of rejected as invalid (RFC 9112 §6.3): Wget 1.x takes the first and truncates `hello` to `hel`; Wget2
  2.3.0 takes the last and exits `0` on `CL:3, CL:5`. Not filed.
- **HTTP/1.0 persistence: TCP connection is reused by default without `Connection: keep-alive`** (RFC 9112 §9.3).
  Fixed in Wget2 2.3.0. Not filed.
- **HTTP/1.0 framing: `Transfer-Encoding: chunked` is accepted and decoded on HTTP/1.0 responses** (RFC 9112 §6.1,
  RFC 1945). Also affects Wget2 2.3.0. Not filed.
- Underspecified: plain HTTP can set and overwrite a `Secure` cookie with a non-`Secure` cookie (allowed by RFC 6265
  (2011) §5.3, disallowed by RFC 6265bis §5.6; also occurs in Wget2 2.3.0).

## uv: lockfile and environment (`demo/uv/`)

uv 0.11.2 and 0.14.0, models of up to 68 states.

- **0.11.2: a failed `uv remove --locked` leaves `pyproject.toml` modified.** Already fixed upstream in 0.12.18:
  https://github.com/astral-sh/uv/issues/21854
- **`uv remove` uninstalls packages that another extra, group or workspace member still declares.** Known upstream and
  open: https://github.com/astral-sh/uv/issues/9012 (reported there for groups).
