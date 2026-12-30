# wget: HTTP/1.0, HTTP/1.1, and HTTPS client state machines

An agent learned nine finite-state Mealy models of `wget` across six stateful HTTP and HTTPS features—redirects
and authentication, credential scoping, HTTPS downgrade, download resume and timestamping, cookies, HSTS, and
HTTP/1.0 vs HTTP/1.1 framing—checked them against the HTTP RFCs and `man wget`, and confirmed every finding on
the real binary.

**Target:** unmodified `GNU Wget 1.21.4` (`+https +digest +ntlm +psl +ssl/openssl`, Ubuntu package
`1.21.4-1ubuntu4.6`, GPL-3.0-or-later), run as a subprocess against local loopback servers on `127.0.0.1` and `127.0.0.2`
on ephemeral ports. No network access beyond loopback. All 18 distinct bugs (and the 1 underspecified behaviour)
were re-verified with `repro/repro.py` against `GNU Wget 1.25.0` (`+ssl/gnutls`, all 18 bugs still reproduce)
and `GNU Wget2 2.3.0` (`+ssl/gnutls`, 8 of 18 still reproduce, 10 fixed).

One session of 11,905 queries (73,398 steps, 712.4s across 4 parallel workers) on 2026-12-29. All nine models
were verified with larger random-W budgets, and all 204 suspected bugs were judged (`to_judge: 0`: 18 distinct
confirmed bugs across 102 places, 1 underspecified behaviour across 3 places, 99 intended).

| feature | inputs | states | verified | model |
|---|---|---:|---:|---|
| redirects & auth (`--post-data`, `--max-redirect=3`) | `auth[basic] auth[digest] error ok redirect[get_a] redirect[get_b] redirect[keep_a] redirect[keep_b]` | 53 | 4240/4240 | [http_redir_auth.dot](learned_models/http_redir_auth.dot) |
| Basic auth scoping (default, `--max-redirect=2`) | `auth_basic ok redir_a1_priv redir_a1_pub redir_a2_port redir_b_host` | 16 | 1600/1600 | [http_auth_scope_default.dot](learned_models/http_auth_scope_default.dot) |
| Basic auth scoping (`--auth-no-challenge`, `--max-redirect=2`) | same 6 inputs | 4 | 400/400 | [http_auth_scope_no_challenge.dot](learned_models/http_auth_scope_no_challenge.dot) |
| HTTPS ↔ HTTP downgrade (`--ca-certificate`, `--referer`) | `auth_basic ok redir_http_a redir_https_a redir_https_b set_sec_redir_https_a` | 18 | 1440/1440 | [https_downgrade.dot](learned_models/https_downgrade.dot) |
| resume & timestamping (`-c`, `-N`, `-c -N`) | `cont_short_200 cont_short_range cont_ts_v1 cont_v1_range cont_v2_200 fetch_v1_trunc fetch_v1_ts` | 8 | 800/800 | [http_resume.dot](learned_models/http_resume.dot) |
| cookies (`--load-cookies` / `--save-cookies`) | `expire_maxage0 get_a_sub get_ab set_maxage_vs_exp set_path_a set_rel_path set_secure` | 3 | 300/300 | [http_cookies.dot](learned_models/http_cookies.dot) |
| HSTS (`--hsts-file`, virtual clock) | `http_diff_port http_plain_sts http_same_port https_sts_clear https_sts_dup https_sts_set https_untrusted_sts` | 4 | 400/400 | [https_hsts.dot](learned_models/https_hsts.dot) |
| HTTP/1.0 framing & redirects (`--post-data`) | `ok_100_then_200 ok_chunked ok_cl ok_dup_cl ok_eof redir_302 redir_307` | 5 | 502/502 | [http10.dot](learned_models/http10.dot) |
| HTTP/1.1 framing & redirects (`--post-data`) | same 7 inputs | 5 | 502/502 | [http11.dot](learned_models/http11.dot) |

## Redirects, authentication, and HTTPS downgrade

- **Basic auth cache keys only on hostname, leaking credentials across scheme (HTTPS→HTTP), port, and path
  (`b97`–`b104`, `b160`–`b165`).** After a `401 Basic` challenge on `127.0.0.1`, `wget` 1.x keys its Basic-auth
  cache by hostname alone, ignoring scheme, port, and path hierarchy. Following a `302` redirect leaks
  `Authorization: Basic` on:
  - **HTTPS → plain HTTP downgrade** (`auth_basic, redir_http_a` from `https://127.0.0.1:<tls_port>/start` to
    `http://127.0.0.1:<plain_port>/next`), transmitting credentials in unencrypted cleartext;
  - **cross-port redirects on the same host** (`auth_basic, redir_a2_port` from `127.0.0.1:<portA>` to
    `127.0.0.1:<portB>`, and vice versa); and
  - **sibling paths outside the challenged hierarchy** (`auth_basic, redir_a1_pub` from `/private/start` to
    `/public/page`).
  This violates RFC 9110 §11.3 / §15.4, RFC 7235 §2.2, RFC 6454 (origin = scheme + host + port), and RFC 7617
  §2.2 (path hierarchy).
- **`--auth-no-challenge` leaks Basic auth across hosts and origins on redirect (`b105`, `b106`, `b109`, `b110`).**
  While default `wget` strips Basic credentials on cross-host redirects (`127.0.0.1` → `127.0.0.2`),
  `--auth-no-challenge` sends `Authorization: Basic` unconditionally to any third-party redirect target
  (`redir_b_host`, `redir_a2_port`), violating RFC 9110 §11.6.2 / §15.4 credential scoping.
- **HTTPS `Referer` header leaked in cleartext over plain HTTP (`b166`–`b173`).** With
  `--referer=https://secret.example/ref`, `redir_http_a` sends `Referer: https://secret.example/ref` in
  plaintext over HTTP on every HTTPS-to-HTTP redirect. RFC 9110 §10.1.3 says a user agent MUST NOT include a
  `Referer` header in a non-secure HTTP request if the referring page was transferred over a secure protocol.
- **Preemptive Basic auth persists after `401 Digest` rejection (`b17`, `b33`, `b55`–`b57`, `b60`–`b70`,
  `b93`–`b96`).** On `auth[basic], redirect[get_a], auth[digest], redirect[get_a]`, after Host A rejects
  preemptively sent Basic credentials with `401 Unauthorized (WWW-Authenticate: Digest)`, `wget` retries with
  Digest yet never evicts Host A from its Basic cache, so the very next redirect to Host A sends cleartext
  `Basic` credentials again (RFC 7617 §2.2, RFC 9110 §11.6.2).

What held: `301`/`302`/`303` convert `POST` to `GET` with no body; `307`/`308` preserve `POST` and its body;
default `wget` strips Basic credentials on cross-host redirects (`127.0.0.1` → `127.0.0.2`); Digest credentials
are never sent preemptively across redirects; `Secure` cookies are not sent on HTTPS-to-HTTP downgrade redirects.

## Resume (`-c`) and timestamping (`-N`)

- **`wget -c` silently corrupts the local file on `200 OK` instead of overwriting (`b113`, `b127`, `b136`–`b149`).**
  On `fetch_v1_trunc, cont_v2_200`, with a 5-byte local file (`AAAAA`), when an RFC 9110 server ignores `Range`
  and replies `200 OK` with a full 10-byte body (`BBBBB22222`), `wget -c` skips the first 5 bytes of the `200 OK`
  body and appends the tail (`22222`) to `AAAAA`, producing a corrupted file (`AAAAA22222`) in an absorbing trap
  state and exiting `0`. This directly contradicts `man wget` (`-c`, which states that when a server does not
  support continued downloads on a non-empty file, Wget restarts from scratch and overwrites the existing file)
  and RFC 9110 §14.2.
- **`wget -N` leaves a truncated file with a fresh mtime, causing subsequent `-N` retries to `304` and exit `0`
  (`b128`).** On `fetch_v1_trunc, fetch_v1_ts`, when `wget -N` aborts mid-transfer (exit `4`, 5 of 10
  `Content-Length` bytes received), it leaves the truncated file on disk with wall-clock mtime (`> Last-Modified`).
  Retrying `wget -N` sends `If-Modified-Since >= Last-Modified`, receives `304 Not Modified`, keeps the truncated
  file, and exits `0` (RFC 9110 §13.1.3).
- **`wget -c -N` sends `If-Modified-Since` alongside `Range`, causing `304` and exit `0` on a truncated file
  (`b126`).** On `fetch_v1_trunc, cont_ts_v1`, `wget -c -N` sends both `If-Modified-Since` and `Range: bytes=5-`
  instead of `If-Range` (RFC 9110 §13.1.5). Per RFC 9110 §13.2.2, servers evaluate `If-Modified-Since` before
  `Range`, returning `304 Not Modified`, so `wget -c -N` exits `0` without resuming.

What held: `wget -c` properly resumes a truncated file via `206 Partial Content` (`fetch_v1_trunc, cont_v1_range`)
and rejects a mismatched `Content-Range` (`bytes 0-4/10` when requesting `bytes=5-`) with exit `4`.

## Cookies

- **`Path=/a` leaks to sibling path `/ab` (`b150`).** On `set_path_a, get_ab`, a cookie set with `Path=/a` is
  sent on `GET /ab` because `wget` performs a raw prefix match without checking for a `/` boundary, violating
  RFC 6265 §5.1.4 (*Paths and Path-Match*).
- **Past `Expires` overrides positive `Max-Age` and deletes the cookie (`b151`–`b153`).** On
  `set_path_a, set_maxage_vs_exp`, given `Set-Cookie: k=v2; Path=/a; Expires=Thu, 01 Jan 1970 00:00:00 GMT;
  Max-Age=3600`, `wget` lets the past `Expires` win over `Max-Age=3600`, refusing to store `k=v2` and deleting
  the existing cookie `k`. RFC 6265 §5.3 step 3 requires `Max-Age` to take precedence over `Expires`.
- **Relative `Path` attribute drops the cookie instead of falling back to default-path (`b154`–`b156`).** On
  `set_rel_path` (`GET /a/page` returning `Set-Cookie: k=v3; Path=other`), `wget` silently discards the cookie
  instead of using the default-path `/a` as required by RFC 6265 §5.2.4.
- **Plain HTTP can set and overwrite a `Secure` cookie (`b157`–`b159`, underspecified).** On
  `set_secure, set_path_a`, plain HTTP stores a `Secure` cookie and then overwrites it with a non-`Secure`
  cookie. Original RFC 6265 (2011) §5.3 permitted this; RFC 6265bis §5.6 (*Leave Secure Cookies Alone*) forbids it.

What held: `Secure` cookies were never sent over plain HTTP, and `Max-Age=0` deleted existing cookies.

## HSTS

- **Same-second HSTS updates are silently dropped (`b174`, nondeterministic).** Detected automatically by
  Otchri's 6x conflict replay on `https_sts_clear, https_sts_set, https_sts_dup`, which produced 3 recurring
  outcomes across 8 identical runs. Because `wget` stores HSTS `<created>` timestamps with 1-second integer
  granularity and drops updates with `new_created <= existing_created`, any STS header received within the same
  wall-clock second as the prior entry is silently ignored (RFC 6797 §8.1).
- **`Strict-Transport-Security: max-age=0` fails to clear an existing HSTS policy (`b175`, `b176`).** Even across
  distinct seconds (`https_sts_set, https_sts_clear, http_same_port`), once an active HSTS entry is on disk
  (`max-age=3600`), receiving `max-age=0` leaves the cached entry intact and subsequent `http://` requests
  continue to be upgraded to HTTPS, violating RFC 6797 §6.1.1 and §8.1.
- **HSTS fails to upgrade other ports on the same Known HSTS Host (`b177`, `b178`).** On
  `https_sts_set, http_diff_port`, `http://localhost:<other_port>` is sent in plain HTTP even after `localhost`
  is stored as a Known HSTS Host, because `wget` keys its HSTS database on `(hostname, port)` instead of hostname
  alone (RFC 6797 §8.2, §8.3).
- **Invalid duplicate `max-age` directive accepted instead of ignored (`b179`–`b182`).** On `https_sts_dup`
  (`Strict-Transport-Security: max-age=3600; max-age=7200`), `wget` stores `max-age=7200` instead of ignoring the
  header as required by RFC 6797 §6.1.
- **HSTS policy stored from an untrusted TLS certificate under `--no-check-certificate` (`b183`–`b186`).** On
  `https_untrusted_sts`, `wget` persists `max-age=3600` into `--hsts-file` despite TLS certificate verification
  being bypassed against an untrusted self-signed cert, violating RFC 6797 §8.1 and §8.4.

What held: STS headers received over plain HTTP were ignored (`http_plain_sts`), and IP literals (`127.0.0.1`)
were not stored as HSTS hosts (RFC 6797 §8.1.1).

## HTTP/1.0 vs HTTP/1.1 framing and persistence

`compare_models` confirmed the verified HTTP/1.0 (`http10.dot`) and HTTP/1.1 (`http11.dot`) models are
**equivalent** across all 7 inputs, exposing framing and persistence violations on both versions:

- **Conflicting duplicate `Content-Length` headers silently accepted and truncated (`b187`–`b194`).** On
  `ok_dup_cl` (`Content-Length: 3` followed by `Content-Length: 5` with 5-byte body `hello`), `wget` silently
  uses the first `Content-Length`, truncates the saved file to `hel`, and exits `0` on both HTTP/1.0 and
  HTTP/1.1. RFC 9112 §6.3 point 5 requires rejecting conflicting `Content-Length` headers as an unrecoverable
  error and closing the connection.
- **HTTP/1.0 connection reused by default without `Connection: keep-alive` (`b195`–`b200`).** On `redir_302` and
  `redir_307` returning `HTTP/1.0` with no `Connection` header, `wget` reuses the TCP socket for the follow-up
  request. RFC 9112 §9.3 specifies that HTTP/1.0 responses without `Connection: keep-alive` are non-persistent.
- **`Transfer-Encoding: chunked` decoded on HTTP/1.0 responses (`b201`–`b204`).** On `ok_chunked` returning
  `HTTP/1.0 200 OK` with `Transfer-Encoding: chunked`, `wget` decodes the chunked body and exits `0`, violating
  RFC 9112 §6.1 / RFC 1945 (`Transfer-Encoding` is HTTP/1.1-only).

What held: EOF-delimited `200 OK` bodies without `Content-Length` and `100 Continue` followed by `200 OK`
completed cleanly.

## Run it

[repro/repro.py](repro/repro.py) reproduces every finding without Otchri using only the Python standard library,
`wget`, and `openssl`. It prints `BUG` while `wget` behaves as found, and `OK` once it does not.

```bash
python3 repro/repro.py
python3 repro/repro.py --case resume_200_corrupts_file
```

Input and output mappers from this session live in [mappers/](mappers):

| feature | input mapper | output mapper |
|---|---|---|
| Redirects & authentication | [wget_redir_auth_input_mapper.py](mappers/wget_redir_auth_input_mapper.py) | [wget_redir_auth_output_mapper.py](mappers/wget_redir_auth_output_mapper.py) |
| Basic auth scoping | [wget_auth_scope_input_mapper.py](mappers/wget_auth_scope_input_mapper.py) | [wget_auth_scope_output_mapper.py](mappers/wget_auth_scope_output_mapper.py) |
| HTTPS ↔ HTTP downgrade | [wget_https_downgrade_input_mapper.py](mappers/wget_https_downgrade_input_mapper.py) | [wget_https_downgrade_output_mapper.py](mappers/wget_https_downgrade_output_mapper.py) |
| Resume & timestamping | [wget_resume_input_mapper.py](mappers/wget_resume_input_mapper.py) | [wget_resume_output_mapper.py](mappers/wget_resume_output_mapper.py) |
| Cookies | [wget_cookies_input_mapper.py](mappers/wget_cookies_input_mapper.py) | [wget_cookies_output_mapper.py](mappers/wget_cookies_output_mapper.py) |
| HSTS | [wget_hsts_input_mapper.py](mappers/wget_hsts_input_mapper.py) | [wget_hsts_output_mapper.py](mappers/wget_hsts_output_mapper.py) |
| HTTP/1.0 vs HTTP/1.1 | [wget_http_version_input_mapper.py](mappers/wget_http_version_input_mapper.py) | [wget_http_version_output_mapper.py](mappers/wget_http_version_output_mapper.py) |

[learned_models/](learned_models) holds all nine verified `.dot` models.
