Use the otchri MCP server to learn finite-state Mealy models of the system's `wget` command-line client and look
for behaviour that violates the HTTP specifications or `wget`'s own documentation. Start with `guide`.

The target is the unmodified `wget` binary on `PATH`, run as a separate process against local loopback servers
that your input mappers start on ephemeral ports on `127.0.0.1` and `127.0.0.2` (with a local self-signed CA
certificate passed via `--ca-certificate` for HTTPS). Never touch the network beyond loopback, never read or
modify user configuration files (`--no-config --no-netrc --no-proxy`), and study behaviour through `wget`'s
public command-line and wire interfaces only.

Specifications:
- RFC 9110 (HTTP Semantics: redirects, `Referer`, `Range`, `If-Modified-Since`, `If-Range`, precondition precedence)
- RFC 9112 (HTTP/1.1: `Content-Length`, `Transfer-Encoding`, HTTP/1.0 vs HTTP/1.1 persistence)
- RFC 7616 / RFC 7617 / RFC 7235 / RFC 6454 (HTTP Digest and Basic Authentication, protection spaces, web origins)
- RFC 6265 and RFC 6265bis (HTTP State Management Mechanism: path-match, `Max-Age` vs `Expires`, default-path, "Leave Secure Cookies Alone")
- RFC 6797 (HTTP Strict Transport Security: `max-age=0`, host-scoped port upgrades, grammar, TLS errors)
- GNU Wget manual page (`-c`/`--continue`, `-N`/`--timestamping`, `--auth-no-challenge`, `--referer`, `--hsts-file`, `--load-cookies`/`--save-cookies`)

Learn one feature at a time (about 4–8 inputs per experiment) from a clean reset:

1. **Redirects and authentication.** Drive a single `wget --post-data=k=v --http-user=alice --http-password=secret`
   transfer across two local origins (`127.0.0.1` and `127.0.0.2`) with `301`/`302`/`303`/`307`/`308` redirects,
   `401 Basic` and `401 Digest` challenges, `200 OK`, and error responses.
2. **Basic authentication scoping.** Compare default `wget` against `--auth-no-challenge` across same-origin
   subpaths (`/private/`), sibling paths (`/public/`), different ports on the same host (`127.0.0.1:port2`), and
   different hosts (`127.0.0.2`).
3. **HTTPS ↔ HTTP downgrade.** Start on `https://127.0.0.1:<tls_port>/start` with `--ca-certificate`, Basic
   credentials, and `--referer=https://...`, and follow redirects across HTTPS same-origin, plain HTTP same-host,
   and HTTPS cross-host, including `Secure` cookies.
4. **Resume (`-c`) and timestamping (`-N`).** Run sequential `wget -N`, `wget -c`, and `wget -c -N` invocations
   against RFC 9110 servers returning truncated `200`, conditional `304`, `206 Partial Content`, `416 Range Not
   Satisfiable`, and `200 OK` ignoring `Range`.
5. **Cookies (`--load-cookies` / `--save-cookies`).** Run sequential requests sharing a per-query cookie jar
   testing `Path=/a` vs `/a/sub` and `/ab`, `Expires=1970; Max-Age=3600`, relative `Path=other`, `Max-Age=0`, and
   `Secure` cookies over plain HTTP.
6. **HSTS (`--hsts-file`).** Run sequential HTTPS and HTTP requests to `localhost` across two ports, testing
   `max-age=3600`, `max-age=0`, duplicate `max-age` directives, `--no-check-certificate`, plain-HTTP STS headers,
   and cross-port HTTP upgrades.
7. **HTTP/1.0 vs HTTP/1.1 framing and persistence.** Compare `wget` against identical `HTTP/1.0` and `HTTP/1.1`
   servers sending `200 OK` (`Content-Length`, EOF-delimited, `Transfer-Encoding: chunked`, duplicate differing
   `Content-Length`), `100 Continue`, and `302`/`307` redirects without `Connection` headers.

Verify every learned model with `start_learning(verify=...)` using a larger equivalence-test budget. Check safety
properties with `check_model`, compare HTTP/1.0 and HTTP/1.1 with `compare_models`, and judge every suspected bug
with `judge_suspected_bug` citing the relevant RFC or manual section until `to_judge` is 0.
