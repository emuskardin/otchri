# Wget download state over HTTP and HTTPS

Otchri learned how GNU Wget 1.21.4 (`1.21.4-1ubuntu4.6`) handles repeated downloads to the same
directory. Both runs used the same local fixture with one file and two revisions, served over HTTP or
HTTPS.

| Transport | States | Live learning queries | Learning experiment | Verification experiment |
|---|---:|---:|---|---|
| [HTTP](model.dot) | 8 | 347 | `experiment_40f9ac74` | `experiment_8d998899` |
| [HTTPS](model-https.dot) | 8 | 346 | `experiment_8d447064` | `experiment_c052cc28` |

## Finding

**`wget -N` can exit successfully with an empty local copy.** Download the file, truncate the local copy
while retaining its modification time, then run `wget -N`. Wget sends `If-Modified-Since`, receives HTTP
304, exits 0, and leaves the file empty. The origin can correctly return 304 because its revision did
not change. The Wget manual describes a size check that triggers a fresh download when the lengths
differ. `wget -N --no-if-modified-since` performed the preliminary HEAD request and restored the local
file. [Wget HTTP timestamping manual](https://getdocs.org/Wget/docs/latest/HTTP-Time_002dStamping-Internals) · [wget(1)](https://manpages.debian.org/bookworm/wget/wget.1.en.html)

## Scope and inputs

Each query resets the origin to its first revision and starts with an empty download directory. Each
download starts a new Wget process. The mapper records the exit status, HTTP method and status, whether
the local copy is current, older, empty or missing, and whether the download changed any files.

| Input | Action |
|---|---|
| `timestamp` | Run `wget -N`. |
| `timestamp_head` | Run `wget -N --no-if-modified-since`. |
| `no_clobber` | Run `wget --no-clobber`. |
| `publish_newer` | Switch the fixture to its second, longer revision with a newer timestamp. |
| `truncate_local` | Empty the local file while preserving its modification time. |
| `remove_local` | Delete the local copy if it exists. |

## Replay with Otchri

Load [adapter.py](adapter.py) with `{"wget": "/usr/bin/wget", "https": true}` and load
[mapper.py](mapper.py). Use `"https": false` for HTTP. The HTTPS fixture needs `openssl` on the path.
Send this word with `query_sul` and `raw: true`.

```json
["no_clobber", "truncate_local", "timestamp", "timestamp_head"]
```

Prepend `publish_newer` to run the same check with the second revision. To reproduce the learning run,
learn the six inputs above with KV and `walks_per_state: 30`, then verify with `walks_per_state: 120`
and `walk_len: 24`. Both runs used the same three scenarios.

```text
timestamp truncate_local timestamp timestamp_head
no_clobber publish_newer no_clobber timestamp
timestamp publish_newer timestamp_head remove_local timestamp
```

The study covers local download state for one fixed URL. Other Wget versions, redirects and other
download modes were outside its scope.
