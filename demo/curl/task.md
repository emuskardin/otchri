Use the otchri MCP server to learn finite-state Mealy models of the system's `curl` command-line client and look
for behaviour that violates the HTTP specifications or `curl`'s own documentation. Start with `guide`.

The target is the unmodified `curl` binary on `PATH`, run as a separate process against local loopback servers
that your input mappers start on ephemeral ports (and self-signed certificates with `-k` for HTTPS). Never touch the
network beyond `127.0.0.1`, never read or modify user configuration files, and study behaviour through `curl`'s
public command-line and wire interfaces only.

Specifications:
- RFC 9110 (HTTP Semantics: redirects, `Referer`, `Upgrade`, `101 Switching Protocols`, idempotency)
- RFC 7616 / RFC 7617 (HTTP Digest and Basic Authentication)
- RFC 6265 and RFC 6265bis (HTTP State Management Mechanism, cookie prefixes, "Leave Secure Cookies Alone")
- RFC 6797 (HTTP Strict Transport Security)
- RFC 9113 (HTTP/2: stream and connection error handling, framing, header validity, retries, `HTTP_1_1_REQUIRED`)
- `curl`'s manual page (`--location`, `--referer`, `--anyauth`, `--cookie`, `--hsts`, `--http2`)

Learn one feature at a time (about 4–9 inputs per experiment) from a clean reset:

1. **Redirects and authentication (`curl -L`).** Start a single `curl -L --max-redirs -1` transfer on HTTPS origin
   `a.example:tls1` and drive it step by step by replying from local loopback servers on `a.example:tls1`,
   `b.example:tls1`, `a.example:tls2`, and `http://a.example:http` (using `--resolve`). Record each follow-up
   request's method, host/port/scheme, body presence, `Authorization` scheme, `Referer` scheme, and custom headers.
   - Compare `-u alice:secret` against `-H "Authorization: Basic ..."` on POST redirects (`301`/`302`/`303` vs
     `307`/`308`) with `-e "...;auto"`.
   - Learn `--anyauth -u alice:secret` across `401 Basic`, `401 Digest`, `401 Digest stale=true`, and cross-origin
     redirects.
2. **Cookies (`curl -b jar -c jar`).** Run sequential `curl` requests sharing a per-query cookie jar file against
   local HTTP and HTTPS servers (`a.example`, `sub.a.example`, `b.example`). Test `Secure` cookies (session and
   persistent), host-only vs `Domain=a.example`, `/p` vs `/` paths, `Max-Age=0`, `-j` (`--junk-session-cookies`),
   and `__Host-` / `__Secure-` prefixes. Fuzz `Set-Cookie` values and attributes (`Path=/`, control bytes,
   `Max-Age=+3600`, `Max-Age=3600abc`, cross-domain, public suffix).
3. **HSTS (`curl --hsts file`).** Run sequential `curl --hsts` requests using `--connect-to` to map ports 80 and
   443 for `a.example`, `sub.a.example`, and `b.example` to local HTTP and HTTPS servers. Learn `max-age=3600`,
   `includeSubDomains`, `max-age=0`, duplicate directives, plain-HTTP STS headers, and subdomain `max-age=0`. Fuzz
   `Strict-Transport-Security` header syntax (`includeSubDomains=true/false`, quoted strings containing `;`,
   `max-age=+3600`, `max-age=3600abc`, comma-separated directives).
4. **HTTP/2 framing, retries, and `h2c` upgrade.** Drive `curl` directly over raw HTTP/2 frames:
   - Stream lifecycle (`--http2-prior-knowledge`): `100`, `103`, `200`, `204`, `DATA`, trailers, `PUSH_PROMISE`,
     and malformed headers. Use an HTTP/2 `PING` barrier so alive steps return quickly and hangs after `GOAWAY`
     are observable.
   - Connection lifecycle & `POST` retry safety (`--http2 -d "k=v"` over TLS ALPN `h2`): `200`, `DATA`,
     `GOAWAY(last_stream_id=0)`, graceful `GOAWAY(last_stream_id=1)`, `RST_STREAM(REFUSED_STREAM)`,
     `RST_STREAM(INTERNAL_ERROR)`, `RST_STREAM(HTTP_1_1_REQUIRED)`, plus connection-level errors and header
     validity checks.
   - `h2c` upgrade and redirects (`curl -L --http2 http://...`): `101 Switching Protocols` with `Upgrade: h2c` vs
     an unrelated `Upgrade: foo`, HTTP/1.1 and HTTP/2 `302` redirects, `GOAWAY(0)`, and `HTTP_1_1_REQUIRED`.

Verify every learned model with `start_learning(verify=...)` using a larger equivalence-test budget. Check safety
properties with `check_model`, compare `-u` and `-H Authorization` with `compare_models`, fuzz header values with
`fuzz_values`, and judge every suspected bug with `judge_suspected_bug` citing the relevant RFC or documentation
until `to_judge` is 0.

Write your input and output mappers in `{WORK}` using absolute paths. Report the `curl` version, every model's size
and verification count, and every confirmed violation or inconsistency with its input sequence and observed output.
