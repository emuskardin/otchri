# curl: HTTP/1.1 and HTTP/2 client state machines

An agent learned eight finite-state Mealy models of `curl` across four stateful HTTP features—redirects and
authentication, cookies, HSTS, and HTTP/2—checked them against the HTTP RFCs, fuzzed header values from learned
states, and confirmed every finding on the real binary.

**Target:** unmodified `curl 8.5.0` (`libcurl/8.5.0`, `OpenSSL/3.0.13`, `nghttp2/1.59.0`, Ubuntu package
`8.5.0-2ubuntu10.18`, curl licence), run as a subprocess against local loopback servers on ephemeral ports. No
network access beyond `127.0.0.1`.

One session of 5,646 queries (39,547 steps, 434.5s across 4 parallel workers) on 2026-12-28. All eight models were
verified with larger random-W budgets, and all 112 suspected bugs were judged (`to_judge: 0`: 16 distinct confirmed
bugs across 73 places, 1 underspecified difference across 6 places, 27 intended, 6 abstraction errors from an
escaped fuzz batch that was re-run with raw bytes).

| feature | inputs | states | verified | model |
|---|---|---:|---:|---|
| redirects (`-u` Basic + POST) | `redir_origin[to_get] redir_origin[keep] redir_host_b[to_get] redir_host_b[keep] redir_port_2[to_get] redir_http[to_get] auth_401_basic ok_200` | 6 | 484/484 | [redirect_basic.dot](learned_models/redirect_basic.dot) |
| redirects (`-H Authorization` + POST) | same 8 inputs | 4 | 324/324 | [redirect_header.dot](learned_models/redirect_header.dot) |
| `--anyauth` (Basic/Digest + redirects) | `auth_401_basic auth_401_digest auth_401_digest_stale redir_origin[to_get] redir_host_b[to_get] redir_port_2[to_get] redir_http[to_get] ok_200` | 7 | 562/562 | [redirect_anyauth.dot](learned_models/redirect_anyauth.dot) |
| cookies (`-b`/`-c`/`-j`) | `set_http[plain] set_http[domain] set_http[delete_dom] set_https[secure_host] set_https[secure_dom] set_https[persistent_sec] get_http_p get_https_p get_https_junk` | 12 | 960/960 | [cookies.dot](learned_models/cookies.dot) |
| HSTS (`--hsts`) | `https_sts[max_age] https_sts[include_sub] https_sts[zero] https_sts[dup_max_age] http_sts https_sub_zero fetch_http_root fetch_http_sub` | 3 | 240/240 | [hsts.dot](learned_models/hsts.dot) |
| HTTP/2 stream framing (`--http2-prior-knowledge`) | `hdr_100 hdr_103 hdr_200 hdr_204 data_chunk data_end trailers_end push_promise` | 6 | 480/480 | [h2_stream.dot](learned_models/h2_stream.dot) |
| HTTP/2 TLS ALPN `h2` POST retries & `GOAWAY` | `hdr_200 data_end goaway_zero goaway_one rst_refused rst_internal rst_http11` | 8 | 640/640 | [h2_conn_retry.dot](learned_models/h2_conn_retry.dot) |
| HTTP/2 `h2c` upgrade + redirects (`-L --http2`) | `upgrade_101_h2c upgrade_101_wrong h1_redir_302 h1_ok_200 h2_redir_302 h2_ok_200 h2_goaway_zero h2_rst_http11` | 5 | 400/400 | [h2c_upgrade.dot](learned_models/h2c_upgrade.dot) |

## Redirects and authentication

- **HTTPS-to-HTTP `Referer` leak on downgrade redirect (`b1`–`b6`).** With `-L -e "https://ref.example/init;auto"`,
  `redir_http[to_get]` (`302` from `https://a.example/start` to `http://a.example/r`) sends
  `Referer: https://a.example:<port>/start` in plaintext over HTTP from every HTTPS state. RFC 9110 §10.1.3 says a
  user agent MUST NOT include a `Referer` header in a non-secure HTTP request if the referring page was transferred
  over a secure protocol.
- **`--anyauth` silently downgrades from Digest to Basic (`b12`–`b14`).** `auth_401_digest, auth_401_basic`: after
  negotiating Digest auth, a `401 Basic` challenge makes `curl` send `Authorization: Basic ...` in base64 cleartext.
- **`--anyauth` forgets a failed Basic attempt after a Digest challenge (`b15`, `b16`).**
  `auth_401_basic, auth_401_digest, auth_401_basic` retries `Basic` a second time, even though
  `auth_401_basic, auth_401_basic` stops immediately and `auth_401_digest, auth_401_basic, auth_401_digest` stops
  immediately.
- **Unbounded retry loop on `401 Digest stale=true` (`b23`, `b24`).** Repeated `auth_401_digest_stale` responses
  (even with the same nonce) self-loop in `s3` indefinitely with no retry cap, and also oscillate indefinitely with
  `auth_401_basic` (`s3 -> s6 -> s3`).
- **`-u` and `-H "Authorization: ..."` differ on a redirect bounce (`b17`–`b22`, underspecified).** On
  `redir_host_b[keep], redir_origin[keep]` (`A -> B -> A`) and `redir_http[to_get], redir_origin[keep]`
  (`HTTPS -> HTTP -> HTTPS`), both strip `Authorization` off-origin, but `-u` keeps credentials dropped on return
  to `A` while `-H Authorization` re-attaches the header (and `307` POST body). RFC 9110 §15.4 does not mandate
  which behaviour is required.

## Cookies

- **Asymmetric bypass of RFC 6265bis "Leave Secure Cookies Alone" (`b25`–`b56`, `b66`, `b67`).** When
  `https://a.example/p/set` holds a `Secure` cookie `c=https_sec; Path=/p; Secure` (`s5`, or persistent in `s3`),
  `curl` blocks `http://a.example/p/set` from setting `c=http_plain; Path=/p`, but allows plain HTTP to inject
  `c=http_dom; Domain=a.example; Path=/` (and host-only `c=fuzz_root; Path=/`). Subsequent `https://a.example/p/check`
  requests send `Cookie: c=https_sec; c=http_dom`. By contrast, `s4` (`Domain=a.example; Path=/; Secure`) blocks
  `Path=/p` over HTTP. RFC 6265bis §5.6 requires checking domain-match and path-match in both directions.
- **Invalid `Max-Age` values persist cookies (`b76`, `b78`).** `Set-Cookie: c=val_trail; Path=/p; Max-Age=3600abc`
  and `Max-Age=+3600` are stored as persistent cookies (surviving `-j` junk-session-cookies) instead of ignoring the
  invalid `Max-Age` attribute per RFC 6265 §5.2.2.

What held: `Secure` cookies were never sent over HTTP; `__Host-` and `__Secure-` prefix rules (including lowercase
`__host-`), `Path=/p` vs `/prefix`, cross-domain and public-suffix domains, nameless cookies, and raw control bytes
(`0x01`, `0x09`, `0x7f`) were all rejected.

## HSTS

- **Valued `includeSubDomains=true` and `includeSubDomains=false` activate `includeSubDomains` (`b81`, `b87`, `b96`).**
  `Strict-Transport-Security: max-age=3600; includeSubDomains=false` upgrades `http://sub.a.example/` to HTTPS.
  RFC 6797 §6.1.2 defines `includeSubDomains` as valueless and requires ignoring the header on syntax errors.
- **Quoted-string `;` inside an unknown directive activates `includeSubDomains` (`b90`, `b84`).**
  `Strict-Transport-Security: max-age=3600; unknown="a; includeSubDomains"` upgrades `http://sub.a.example/` to
  HTTPS instead of ignoring the unknown directive's quoted-string value (RFC 6797 §6.1).
- **Invalid `max-age` and comma-separated headers activate HSTS (`b93`, `b94`, `b95`).** `max-age=+3600`,
  `max-age=3600abc`, and `max-age=3600, max-age=0` all enable HSTS for `a.example` instead of being ignored
  (RFC 6797 §6.1, §6.1.1).

What held: plain-HTTP STS headers were ignored; `max-age=0` cleared HSTS; duplicate `max-age` (`;`-separated) and
duplicate `includeSubDomains` were ignored; valid quoted `max-age="3600"` was accepted; non-default port `8080` was
upgraded.

## HTTP/2

- **Client hangs indefinitely after sending `GOAWAY` on connection errors (`b97`–`b103`, `b105`–`b110`).** On every
  HTTP/2 connection-level error—`DATA` before `HEADERS` (`s0`), `PUSH_PROMISE` in any open state (`s0`, `s2`, `s3`,
  `s4`, `s5`, despite `SETTINGS_ENABLE_PUSH=0`), `PING` with length 4 (`FRAME_SIZE_ERROR`), `SETTINGS` on stream 1,
  `WINDOW_UPDATE(0)` on stream 0, and unexpected `CONTINUATION`—`curl` sends `GOAWAY(PROTOCOL_ERROR)` or
  `GOAWAY(FRAME_SIZE_ERROR)` and never closes the TCP connection or aborts the transfer, over both
  `--http2-prior-knowledge` and TLS ALPN `h2`. RFC 9113 §5.4.1 requires closing the TCP connection after sending
  `GOAWAY` for an error condition. Stream-level errors (`RST_STREAM`) exit cleanly with code 92.
- **Non-idempotent `POST` silently retried over HTTP/1.1 on `HTTP_1_1_REQUIRED` after `200` headers (`b104`).** On
  `curl --http2 -d "k=v"` over TLS ALPN `h2`, `hdr_200, rst_http11` causes `curl` to reconnect with ALPN `http/1.1`
  and re-send the `POST` a second time, exiting 0. `GOAWAY(0)` and `RST_STREAM(REFUSED_STREAM)` properly abort
  (`EXIT(56)`) once `200` headers arrive (and cap pre-header retries at 5). RFC 9113 §8.7 forbids automatically
  retrying a non-idempotent method unless the client knows it was not processed.
- **`curl --http2` ignores the `Upgrade` header on `101 Switching Protocols` (`b111`).** On `upgrade_101_wrong`
  (`HTTP/1.1 101 Switching Protocols` with `Upgrade: foo`), `curl` sends the HTTP/2 client preface and completes a
  full HTTP/2 transfer instead of requiring `Upgrade: h2c` (RFC 9110 §15.2.2, RFC 7540 §3.2).
- **Malformed HTTP/2 response headers accepted (`b112`).** Leading or trailing ASCII whitespace in a field value
  (`x-b: " val"`, `x-b: "val "`, forbidden by RFC 9113 §8.2.1) and `te: trailers` in a response (permitted only in
  requests by RFC 9113 §8.2.2) exit 0 instead of rejecting the stream as malformed.

What held: `connection`, `transfer-encoding`, `te: gzip`, uppercase field names, `:status: 101`, duplicate
`:status`, `:method` in response, empty field names, NUL/CR in values, `Content-Length` mismatch, `DATA` on `204`,
trailers without `END_STREAM`, unknown frame types, and graceful `GOAWAY(last_stream_id=1)` all behaved per
RFC 9113.

## Run it

[repro/repro.py](repro/repro.py) reproduces every finding without Otchri using only the Python standard library,
`curl`, and `openssl`. It prints `BUG` while `curl` behaves as found, and `OK` once it does not.

```bash
python3 repro/repro.py
python3 repro/repro.py --case h2_hang_after_goaway
```

Input and output mappers from this session live in [mappers/](mappers):

| feature | input mapper | output mapper |
|---|---|---|
| Redirects & authentication | [curl_redirect_input_mapper.py](mappers/curl_redirect_input_mapper.py) | [curl_redirect_output_mapper.py](mappers/curl_redirect_output_mapper.py) |
| Cookies | [curl_cookie_input_mapper.py](mappers/curl_cookie_input_mapper.py) | [curl_cookie_output_mapper.py](mappers/curl_cookie_output_mapper.py) |
| HSTS | [curl_hsts_input_mapper.py](mappers/curl_hsts_input_mapper.py) | [curl_hsts_output_mapper.py](mappers/curl_hsts_output_mapper.py) |
| HTTP/2 stream framing | [curl_h2_stream_input_mapper.py](mappers/curl_h2_stream_input_mapper.py) | [curl_h2_stream_output_mapper.py](mappers/curl_h2_stream_output_mapper.py) |
| HTTP/2 TLS ALPN `h2` retries & headers | [curl_h2_conn_input_mapper.py](mappers/curl_h2_conn_input_mapper.py) | [curl_h2_stream_output_mapper.py](mappers/curl_h2_stream_output_mapper.py) |
| HTTP/2 `h2c` upgrade & redirects | [curl_h2c_upgrade_input_mapper.py](mappers/curl_h2c_upgrade_input_mapper.py) | [curl_h2c_upgrade_output_mapper.py](mappers/curl_h2c_upgrade_output_mapper.py) |

[learned_models/](learned_models) holds all eight verified `.dot` models.
