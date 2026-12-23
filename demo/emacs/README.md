# Emacs: the C-x prefix and incremental search

GNU Emacs 29.4 (`-Q -nw`), driven by single key presses on a pty. An agent learns two small Mealy machines over a
handful of keys, the `C-x` prefix machine and incremental search (`C-s`, `C-r`), and checks them against the Emacs
documentation and `isearch.el`. No bug found. The 10 candidates that came from the models were replayed on the real
Emacs and reproduced; all 12 candidates are retracted as expected behaviour. The demo shows two things the other demos
do not: a target with a user interface, and a state that no output shows (below).

## Setup

This demo is not a `record.sh` recording. It was run in an interactive Claude Code session that had a shell and was
directed step by step in chat: the session wrote [the adapter](emacs_adapter.py) and the two mappers as files and called
the Otchri tools through [drive.py](../drive.py), one JSON file of calls at a time ([calls/](calls)). [task.md](task.md)
is the task in the form the other demos use. It was written afterwards from the adapter, the mappers and the call files;
no agent was given it, and it has not been run.

Emacs runs inside bubblewrap: no network, no host files (a read-only `/usr`, a private `/tmp` that is also `HOME`), an
empty environment. The only thing shared with the host is a private directory with Emacs's server socket. No input opens
a file or a shell; the sandbox is there for the keys that could (`C-x C-f`, `M-!`).

- **Inputs** are single keys written to the pty, so Emacs sees what a terminal would send: `c_x c_c c_g c_s c_r ret
  key_a key_b key_h`. The config is `{"text": ..., "read_only": bool}`: a read-only buffer keeps text, point and mark
  fixed, which isolates the key machine from the editing state.
- **State** is read through the server socket with `emacsclient`. A step is done when Emacs has taken the key off the
  pty, has been left alone for a short quiet window, and two reads of the state agree. These windows are how time is
  abstracted away.
- **A key is written only when Emacs is idle.** `C-g` becomes SIGINT at once, so a `C-g` written while Emacs still
  finishes the previous `emacsclient` request quits that request instead of the command (`Quit emacsclient request`).
  The first adapter did not wait; a verify job refuted the first model because of it (below).
- **Unfinished key sequences** (`C-x` and the like) are read from `this-command-keys-vector`, not from the echo area:
  Emacs shows the echo only if a timer is not interrupted, and every `emacsclient` request interrupts it.
- `TERM=vt100`: for xterm-like terminals Emacs asks about the terminal's capabilities and waits about 2 s for an answer
  a bare pty never gives, which made every reset take 2.1 s instead of 0.13 s.

To run it again (needs `bwrap` and `emacs-gtk` 29.4):

```bash
uv sync --all-extras
.venv/bin/python demo/drive.py demo/emacs/project demo/emacs/calls/p10.json   # A: learn and verify, fixed adapter
.venv/bin/python demo/drive.py demo/emacs/project demo/emacs/calls/i4.json    # B: learn and verify
```

Run again from this folder on 2026-12-23, `p10.json` learned the 8 states and verified them (13 minutes on a loaded
machine). `i4.json` learned the same 37 states as above; its verify job (3700 tests, about 100 runs a minute) was
stopped before it finished, so the verification of B was not repeated.

The run writes the Otchri project to `demo/emacs/project/` (ignored by git). `drive.py` replaces `$DEMO` in the call
files by this folder. Verify mode (`start_learning(verify=job)`) needs `load_adapter` with the same file and config the
job used. Call files that check, replay or retract (`check_model`, `run_word(candidate=...)`, `record_finding`) name
jobs (`job_...`) and candidates (`c7`) of the original project, whose trace store is not committed. They show what was
asked; to run one on your own project, replace the ids by those of your run. The adapter's docstring is longer than in
the version the jobs ran on, and some lines were rewrapped for the linter; the code is the same.

## Findings

### A. The C-x prefix (text `ab`, read-only; alphabet `c_x c_g c_c key_a`)

| step | result |
|---|---|
| learned, first adapter version | 8 states, 308 of 308 tests passed |
| verify, 200 walks per state | **refuted**: 81 of 82 tests, one stored run saw `Quit emacsclient request` instead of `Quit` |
| learned again on the fixed adapter | 8 states, the same model |
| verify, 200 walks per state | **verified**, 1600 of 1600 tests |

The refutation was the adapter, not Emacs, and the verify job found it from a stored run. After the fix, 4800 key
presses in 12 parallel Emacs processes gave no swallowed key, and each process saw a single outcome for the same 10-key
word (before the fix, several).

The model: `C-x` is a pending prefix; `C-x C-c` exits (a terminal state); `C-x C-x` is "No mark set in this buffer";
`C-x a` is another pending prefix, and so is `C-c`. Any key that completes no command is `undefined`. After `C-c C-x`
(or `C-x a C-x`), another `C-x` extends the pending sequence (`C-c C-x C-x`); the next `C-x` then runs `C-x C-x`. Two
things that look odd and are not bugs: `C-g` inside a pending sequence is "C-x C-g is undefined", not "Quit" (also on a
plain pty without the sandbox); and in a read-only buffer `a` says "Buffer is read-only".

### B. Incremental search (text `a`, read-only; alphabet `c_s c_r key_a key_b c_g`)

| step | result |
|---|---|
| learned, KV, 40 walks per state | 37 states, 1480 of 1480 tests passed |
| verify, 100 walks per state | **verified**, 3700 of 3700 tests |

Earlier attempts, whose calls are kept: with the alphabet containing `ret` and the text `"ab\nab\n"` the mapper gave 121
distinct outputs, because `C-s RET` with an empty search string opens a minibuffer (`Search: `) whose contents grow, so
`search-nonincremental-instead` is now nil and `ret` was dropped. The text `"ab\nab\n"` then needed more than 80 states,
and `"aa"` 81 states (stopped at the state budget): a finite machine, but a large one (search string x direction x
failing x wrapped x point). One character fits in 37.

What the model shows:

- `C-s` and `C-r` on an empty string do nothing visible; `a` finds the match (point moves), the next `C-s` fails, the
  one after wraps ("overwrapped" when the search was already wrapped once).
- `C-g` in a successful search quits and restores point (`Quit pt=1`); in a failing one it pops back to the last
  success.
- **A state the output does not show.** `C-s C-s` and `C-r C-r` on an empty string print the same as `C-s`, but `C-g`
  then does not quit. In `isearch.el`, the second `C-s` with an empty search ring sets `isearch-error` ("No previous
  search string"), and `isearch-abort` quits only when there is no error. The mapper does not show the error; learning
  found the state through `C-g`. The ring is always empty here, because `ret` is not in the alphabet.

Checks on the model: `never c_g / Quit pt=2` holds (quitting restores point); `requires` `wrapped` after `failing`
holds; `same_state` of `[c_s]` against `[c_s, c_s]` is false (told apart by `C-g`); `suspicious` found 7 candidates
(`c6` to `c12`), all reproduced on Emacs and retracted: after a failing search the same key means something else.

### Retracted candidates

`c1` to `c3` (prefix model: the same key gives another output after another prefix key), `c4` and `c5` (two `never`
properties for exit that were badly formed: they matched the self-loops of the terminal state, and `C-x C-c` is
documented), `c6` to `c12` (incremental search, above).

### Otchri friction met

- `output_variety` calls a real output-budget overrun `outputs_too_fine` (the open bug in [AGENTS.md](../../AGENTS.md)):
  messages that echo whole key sequences exceeded 40 outputs although each is a finite set.
- `start_learning(verify=...)` needs `load_adapter` again with the same file and config; the error says so.
- A job lives only while the server process lives, so starting and waiting must happen in one session.
- The adapter must never turn its own fault into an output symbol: it raises, and no symbol reaches the model.

## What is in this folder

| file | what it is |
|---|---|
| `emacs_adapter.py` | the adapter |
| `emacs_prefix_mapper.py`, `emacs_isearch_mapper.py` | output symbols: the pending key sequence and echo message (prefix); the search direction, failing, wrapped, empty or not, and point (incremental search) |
| `task.md` | the task in the form of the other demos, reconstructed after the runs; not the text the session was given, and not run |
| `calls/` | the call files in the order they ran (`p*` prefix, `i*` incremental search) and their outputs (paths shortened). `i4.stopped.out` is a run that was stopped by hand |
| `learned_models/` | each model as text (per state: how it is reached, its moves and its self-loops) and as Graphviz `.dot`: `prefix_pending_x` (the first adapter), `prefix_pending_x_fixed_adapter` and `isearch_text_a`. Written from the project's event log with [export_models.py](../export_models.py) |

The Otchri project of the run (traces, jobs and candidates) is not committed.
