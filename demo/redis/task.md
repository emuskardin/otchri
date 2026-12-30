Use the otchri MCP server to learn how Redis handles transactions (`MULTI`, `EXEC`, `DISCARD`, `WATCH`) with
learning-based testing: learn a model in eight steps, each adding inputs, check each model against Redis's
documentation, compare it with a reference that you write yourself, and replay every finding on the real server.

The target is Redis 7 in a Docker container that your input mapper owns: the image `redis:7-alpine`. Do not use another
image. Docker lets whoever runs it act as root, so start only containers of that image, with these settings, and remove
every container you start:

- `--network none`, a read-only root file system with an 8 MB tmpfs on `/data`, `--cap-drop ALL`, `--security-opt
  no-new-privileges`, 128 MB of memory, 64 processes, 1 CPU, not privileged, the caller's uid and gid (`--user`), and no
  published port
- the label `otchri-experiment=redis`, and a life of two hours in case the input mapper dies without removing the container
- Redis started with `--save "" --appendonly no`, listening only on a unix socket in a private temporary directory (mode
  0700), which is mounted into the container and is the only thing that is

One container per input mapper process (Otchri starts one process per worker). Talk to Redis over the socket in RESP2 with
the Python standard library; no client library is installed. `setup` starts the container. `reset` does not (that takes
about a second): it opens new connections, runs `FLUSHALL` and checks that `DBSIZE` is 0, which clears the data and the
transaction state, since `MULTI` and `WATCH` belong to the connection. If the container is gone, start a new one. If
Redis is running but does not answer, raise an error: a fault of the input mapper is never an output symbol. Teardown removes
the container and the temporary directory.

Inputs are single commands on the key `a` with the constant value `1`. Every action waits for its reply, so the order of
two clients is fixed by the input word. `INCR` and `APPEND` are left out on purpose: their values grow, which is a
counter.

- first connection: `set_a`, `get_a`, `del_a`, `watch_a`, `multi`, `exec`, `discard`; `bad` (`SET` without arguments,
  refused at once); `set_nx` (`SET a 1 NX`) and `set_xx` (`SET a 1 XX`); `unwatch`; `conn_reset` (the `RESET` command;
  the name keeps it apart from the input mapper's own reset); `flushall`; `sadd_a` (`SADD a 1`)
- a second connection, another client: `other_set_a` (`SET a 1`), `other_del_a` (`DEL a`) and `other_sadd_a` (`SADD a
  1`)

The output is the kind of the reply: `ok`, `queued`, `val 1`, `nil`, `int N`, `error TEXT`, and for the reply of `EXEC`
`array empty`, `array ok` (every element a normal reply), `array with error`, or `nil array` (the watched key changed).
The elements of an array are left out: they grow with the queue.

The steps, each learned from reset (40 walks per state for step 1, 150 for the others) and then verified with a larger
test (`start_learning(verify=...)`, 150 walks per state for step 1, 400 for the others; a verify experiment does not
keep the limits of the learning experiment, so pass them again):

1. one connection: `set_a get_a del_a watch_a multi exec discard bad`
2. a second client: `set_a get_a watch_a multi exec discard other_set_a other_del_a`
3. conditional writes: `set_a set_nx set_xx del_a get_a watch_a multi exec`
4. both together: `set_nx set_xx other_set_a other_del_a watch_a multi exec get_a`
5. connection resets: `set_a get_a watch_a multi exec unwatch conn_reset flushall`
6. run-time errors in `EXEC`: `set_a sadd_a get_a del_a multi exec discard bad`; key `a` is now absent, a string or a
   set, and `SADD` fails with `WRONGTYPE` on a string, in `MULTI` only at `EXEC`
7. a set key with watch and the second client: `set_a sadd_a get_a watch_a multi exec other_set_a other_del_a`
8. the second client's `SADD`: `set_a sadd_a watch_a multi exec other_set_a other_sadd_a other_del_a`

For each step, before anything runs, write into {WORK}: the expected outputs of 10 to 30 words with a reason each, pairs
of histories that you expect to end in the same state or not, and the number of states with your reasoning. Run the
words with `query_sul` and compare. Then learn, verify, and write a reference input mapper for the same inputs in plain
Python from the documentation, learn it with the same output mapper, and compare the two models with
`compare_models`, which sends every difference to both. A difference is either Redis or your reading of the
documentation. A verify experiment that refutes a model learned with few walks per state is not a bug in Redis:
find the word, replay it, and learn again with more.

Check each model with `check_model`, for example: `EXEC` answers a nil array only after a `WATCH` and a write that
changed the key since the last `EXEC` (`requires`); no input but `EXEC` answers an array (`never`); after a refused
command, `EXEC` answers no array until the next `MULTI` or `DISCARD` (`absent_after`); your pairs (`same_state`); and
`suspicious`. Add to each batch a control, a claim that is too strong on purpose, which has to fail. Give
every suspected bug a category with `judge_suspected_bug`, with the sentence of the documentation that decides it.

Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the input mapper's temporary
directories and the containers you start.

Finish with a short report: per step, the size of the model, whether it is verified and equivalent to the reference, how
your predicted state count compares, and each behaviour that the documentation does not describe.
