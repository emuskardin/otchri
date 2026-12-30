# cat: GNU coreutils 9.4 as a streaming filter

`cat` as a filter: lines go in on stdin, output comes back, and the reader of stdout can go away. An agent learned it for
several flag sets and checked the models against the GNU documentation. **No bug found.**

**Target:** the system's unmodified `cat` (GPL-3.0-or-later), run as a separate process in a bubblewrap sandbox without
network. The input mapper's config gives the flags: `{"flags": ["-s"]}`.

| input | what it does |
|---|---|
| `line`, `blank`, `partial` | write `abc` and a newline, only a newline, `abc` without a newline |
| `special` | write a line with a tab, a carriage return, a control character and a UTF-8 letter |
| `crblank` | write an "empty" line that holds a carriage return |
| `eof` | close stdin and wait for `cat` to exit |
| `drop_reader` | the reader of stdout goes away; `cat` dies from SIGPIPE |

A step ends when `cat` has read its input and has been quiet for 30 ms. The output mapper masks line numbers as `#`, so that the
model stays finite.

## Results

| models | flags and states |
|---|---|
| `stdin_*`: all inputs but `drop_reader` | none 2, `-s` 4, `-n` 3, `-b` 3, `-E` `-T` `-v` `-A` 2 each, `-ns` `-bs` 4 each |
| `reader_*`: `line blank partial drop_reader eof` | none 5, `-s` 8, `-n` 6; each verified with 200 walks per state |

`-b` overrides `-n` in every order and spelling tried: `compare_models` finds the models equivalent.

## Files

[cat_input_mapper.py](cat_input_mapper.py), [cat_output_mapper.py](cat_output_mapper.py), [learned_models/](learned_models), and
[task.md](task.md). The task was written after the runs, which were directed in chat; no agent has been given it.
