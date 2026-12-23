# cat: GNU coreutils 9.4 as a streaming filter

`cat` run as a filter: lines go in on stdin, output comes back, and the reader of stdout can go away. An agent learns a
Mealy machine of it for several flag sets (`-s`, `-n`, `-b`, `-E`, `-T`, `-v`, `-A` and some combinations) and checks it
against the GNU documentation. No bug found: every learned behaviour matches the documentation. The demo is here as an
example of a small target with no finding, and of a model that is learned for many configurations of one adapter.

## Setup

This demo is not a `record.sh` recording. It was run in an interactive Claude Code session that had a shell and was
directed step by step in chat: the session wrote [the adapter](cat_adapter.py) and [the mapper](cat_mapper.py) as files
and called the Otchri tools through [drive.py](../drive.py), one JSON file of calls at a time ([calls/](calls)). The
other demos give the agent only Otchri; here the same tool calls can be run again without an agent. [task.md](task.md)
is the task in the form the other demos use. It was written afterwards from the adapter, the mappers and the call files;
no agent was given it, and it has not been run.

`cat` runs as a child process of the adapter inside bubblewrap: no network, no host files (a read-only `/usr` and a
private `/tmp`), an empty environment, and no file arguments. The flags come from the adapter's config,
`config={"flags": [...]}`.

| input | what it does |
|---|---|
| `line`, `blank`, `partial` | write `abc` and a newline, only a newline, `abc` without a newline |
| `special` | write a line with a tab, a carriage return, a control character and a UTF-8 letter |
| `crblank` | write a CRLF line, an "empty" line that holds a carriage return |
| `eof` | close stdin and wait for `cat` to exit |
| `drop_reader` | the reader of stdout goes away; `cat` dies from SIGPIPE (exit 141) |

Time is abstracted by a fixed settle window: a write counts as handled once `cat` has consumed the pipe and its stdout
has been quiet for 30 ms. The mapper turns each step into the escaped output, whether anything went to stderr, whether
the reader is gone, the state of stdin and the exit code. Line numbers (`-n`, `-b`) are masked as `#`, so the counter
stays finite state; their digits were checked on raw runs (`calls/c9.out`), not in the model.

To run it again (needs `bwrap`; GNU `cat` is the system's):

```bash
uv sync --all-extras
.venv/bin/python demo/drive.py demo/cat/project demo/cat/calls/c5.json   # load the adapter and the mapper
.venv/bin/python demo/drive.py demo/cat/project demo/cat/calls/c6.json   # the first table below, as one batch
```

Run again from this folder on 2026-12-23, the pair gave the state counts of the first table below.

`c6.json` names the six inputs of the first alphabet. The call as recorded left it out, because the adapter then had
exactly those six inputs; `drop_reader` came later, and without the alphabet the batch learns seven inputs and larger
models.

The run writes the Otchri project to `demo/cat/project/` (ignored by git). `drive.py` replaces `$DEMO` in the call files
by this folder. A job lives only as long as the session, so each file starts its jobs and waits for them. Verify mode
(`start_learning(verify=job)`) needs `load_adapter` with the same file and config the job used.

Call files that check, replay or retract (`check_model`, `run_word(candidate=...)`, `record_finding`) name jobs
(`job_...`) and candidates (`c7`) of the original project, whose trace store is not committed. They show what was asked;
to run one on your own project, replace the ids by those of your run.

## Findings

First alphabet `blank crblank eof line partial special` (stdin only, KV, 30 to 40 walks per state), without
`drop_reader`:

| flags | states |
|---|---|
| none | 2 |
| `-s` | 4 |
| `-n` | 3 |
| `-b` | 3 |
| `-E`, `-T`, `-v`, `-A` | 2 each |
| `-ns`, `-bs` | 4 each |

Alphabet `line blank partial drop_reader eof`, with the reader that goes away, each model verified with 200 walks per
state:

| flags | states | verified |
|---|---|---|
| none | 5 | yes |
| `-s` | 8 | yes |
| `-n` | 6 | yes |

`-b` overrides `-n`: `-b`, `-bn`, `-nb`, `--number-nonblank --number` and `-n -b` are 3 states each and pairwise
equivalent (`check_model(kind='equivalent')`); `-b` against `-n` differs on `blank`, as it must.

Two candidates came out of the models, both retracted as documented behaviour: `-s` squeezes a repeated blank line, and
`-b` against `-n` numbers blank lines differently.

## What is in this folder

| file | what it is |
|---|---|
| `cat_adapter.py`, `cat_mapper.py` | the adapter and the mapper |
| `task.md` | the task in the form of the other demos, reconstructed after the runs; not the text the session was given, and not run |
| `calls/` | the call files `c*.json` in the order they ran, and the outputs `c*.out` that were kept (the paths in them are shortened) |
| `learned_models/` | the 13 models above, each as text (per state: how it is reached, its moves and its self-loops) and as Graphviz `.dot`: `stdin_<flags>` for the stdin-only alphabet, `reader_<flags>` with `drop_reader`. Written from the project's event log with [export_models.py](../export_models.py) |

The Otchri project of the run (traces, jobs and candidates) is not committed.
