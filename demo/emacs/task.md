Use the otchri MCP server to learn two small Mealy machines of GNU Emacs 29 driven by single key presses, the `C-x`
prefix and incremental search, and check them against the Emacs documentation. Look for behaviour that the documentation
does not describe, and for states that the outputs do not show.

Run `emacs -Q -nw` on a pty inside bubblewrap, so that it has no network and no host files: `bwrap --unshare-all
--die-with-parent --new-session --clearenv`, a read-only bind of `/usr` with the usual symlinks, `/proc`, `/dev`, and a
private tmpfs `/tmp` that is also `HOME`. The only thing shared with the host is a private directory that holds Emacs's
server socket. No input opens a file or a shell; the sandbox is there for the keys that could (`C-x C-f`, `M-!`). Set
`TERM=vt100`: for xterm-like terminals Emacs asks the terminal about its capabilities and waits about 2 s for an answer
that a bare pty never gives. Reset kills Emacs and starts a new one, and has to be fast (a fraction of a second).

Inputs are single keys written to the pty, so that Emacs sees what a terminal would send: `c_x` (C-x), `c_c` (C-c),
`c_g` (C-g), `c_s` (C-s), `c_r` (C-r), `ret`, `key_a`, `key_b` and `key_h`. The config is `{"text": ..., "read_only":
bool}`: the initial text of `*scratch*`, and whether it is read-only (a read-only buffer keeps text, point and mark
fixed, which isolates the key machine from the editing state). An init file for the input mapper sets `echo-keystrokes` to 0
and `search-nonincremental-instead` to nil.

The input mapper reads the state through the server socket with `emacsclient`, run outside the sandbox and talking only to
the socket. An Emacs Lisp function returns, as JSON, the pending key sequence (from `this-command-keys-vector`: the echo
area shows it only if a timer is not interrupted, and every `emacsclient` request interrupts it), the last message,
point, whether a search is running with its direction and whether it fails, has wrapped and has a string, and whether
the minibuffer is open. A step is done when Emacs has taken the key off the pty, has been left alone for a short quiet
window, and two reads of the state, a short time apart, agree. Write a key only when Emacs is idle (asleep, no CPU use
for a few samples): `C-g` becomes SIGINT at once, so a `C-g` written while Emacs still answers the previous
`emacsclient` request quits that request instead of the command. If Emacs does not answer, raise an error: a fault of
the input mapper is never an output symbol.

Experiments, each from reset:

- A. The `C-x` prefix: text `ab`, read-only, inputs `c_x c_g c_c key_a`. The output is the pending key sequence (`C-x`,
  `C-x a`, `C-c C-x`), otherwise the message in the echo area. Every `<keys> is undefined` is one symbol, `undefined`,
  because the message repeats the whole typed sequence and its variety grows with the history.
- B. Incremental search: text `a`, read-only, inputs `c_s c_r key_a key_b c_g`. While searching, the output is the
  direction, whether the search is failing, wrapped or overwrapped, whether the search string is empty, and point; the
  string itself is left out, because it grows with every key. Outside a search it is the message and point. Leave `ret`
  out: `C-s RET` with an empty string opens a minibuffer whose contents grow.

Before learning A, say briefly which states you expect, and check the learned model against that. Verify each model with
a larger test (`start_learning(verify=...)`, 200 walks per state for A and 100 for B). If a verify experiment refutes a
model, find out whether the input mapper or Emacs caused it before you change anything.

Check the models against the documentation of key bindings and of incremental search with `check_model`: for example
that `C-g` and `C-c` alone never exit Emacs and that it exits only right after `C-x` (the output `emacs exited (status
0)` ends a run), and that a wrapped search is preceded by a failing one. Use `suspicious` and `same_state`: a state that
the output does not show is one where two histories print the same but a later key gives different outputs. Replay every
suspected bug with `query_sul(suspected_bug=...)` and explain it before you report it.

Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the input mapper's temporary
directories.

Finish with a short report: per experiment, the size of the model and whether it is verified; each behaviour that the
documentation does not describe; each state that no output shows, and why; and each fault of the input mapper that a verify
experiment exposed.
