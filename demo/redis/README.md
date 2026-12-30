# Redis: transactions, watch and a second client

Redis 7.4.12 in a Docker container, learned in eight steps. **No bug found:** every model matches the documentation of
transactions, and seven of the eight were compared with a reference, with 0 differences.

**Target:** the official Docker image [`redis:7-alpine`](https://hub.docker.com/_/redis), unmodified; there is no
Dockerfile. The tag moves: the runs used Redis 7.4.12, digest `sha256:7f7d30b7fdd0...`. Redis 7.4 is source-available (RSALv2 or SSPLv1), not open source. The
demo runs it locally as a test target and contains none of it. The input mapper speaks the protocol with a small client of its
own.

| model (`*_8_inputs`) | inputs | states |
|---|---|---|
| `transactions` | `set_a get_a del_a watch_a multi exec discard bad` | 16 |
| `two_clients` | `set_a get_a watch_a multi exec discard other_set_a other_del_a` | 19 |
| `conditional_writes` | `set_a set_nx set_xx del_a get_a watch_a multi exec` | 12 |
| `two_clients_conditional_writes` | `set_nx set_xx other_set_a other_del_a watch_a multi exec get_a` | 19 |
| `resets` | `set_a get_a watch_a multi exec unwatch conn_reset flushall` | 14 |
| `runtime_errors` | `set_a sadd_a get_a del_a multi exec discard bad` | 27 |
| `watch_types` | `set_a sadd_a get_a watch_a multi exec other_set_a other_del_a` | 45 |
| `foreign_sadd` | `set_a sadd_a watch_a multi exec other_set_a other_sadd_a other_del_a` | 38 |

Every model is verified with new tests, 150 walks per state for the first and 400 for the others. `other_*` is a second
client; `bad` is a command that Redis refuses at once.

## What the models show

- A command refused while queued dooms the transaction (`EXECABORT`). A command that fails at `EXEC` does not: the others
  still run, and nothing is rolled back.
- Only a write that changes the key breaks a watch. A failed `SET NX` or `XX`, a `DEL` of a missing key and a `SADD` of a
  member that is there do not.
- A second `WATCH` does not repair a broken watch. `UNWATCH` and `RESET` do, but a queued `UNWATCH` comes too late.

## Verify with more tests than you learned with

The first model with two clients, learned with 40 walks per state, had 17 states and passed all its tests. Its
verification with 150 refuted it: `watch_a multi get_a exec other_del_a` answers 0, not 1. Learned again with 150, it has
19.

## How it was checked

From the third step on, expected outputs were written down before Redis ran, and Redis matched all of them. The references
were small Python programs of our own that state the documented rules. They are not kept here.

**Not covered:** several keys or databases, expiry, scripts, persistence, and more than two connections.

## Files

[redis_input_mapper.py](redis_input_mapper.py), [redis_output_mapper.py](redis_output_mapper.py), [learned_models/](learned_models), and
[task.md](task.md). The task was written after the runs, which were directed in chat; no agent has been given it.

The input mapper needs Docker. It starts one container per worker, without network, and removes it. After a hard kill a
container stops by itself within two hours; to remove it sooner:

```bash
docker rm -f $(docker ps -aq --filter label=otchri-experiment=redis)
```
