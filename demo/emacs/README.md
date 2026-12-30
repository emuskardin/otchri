# Emacs: the C-x prefix and incremental search

GNU Emacs 29.4, driven by single key presses on a terminal. An agent learned two small models and checked them against the
Emacs documentation. **No bug found.**

**Target:** the system's unmodified Emacs (GPL-3.0-or-later), run as a separate process (`-Q -nw`) in a bubblewrap sandbox
without network. The input mapper writes keys to the terminal and reads the state with `emacsclient`. It needs `bwrap` and
`emacs-gtk`.

| model | inputs | states | verified |
|---|---|---|---|
| `prefix_pending_x`: unfinished key sequences | `c_x c_g c_c key_a` | 8 | 1,600 of 1,600 tests |
| `isearch_text_a`: incremental search in the text `a` | `c_s c_r key_a key_b c_g` | 37 | 3,700 of 3,700 tests |

## What the models show

- **A state that no output shows.** `C-s C-s` on an empty search prints the same as `C-s`, but `C-g` then does not quit.
  Learning found the difference through `C-g`.
- `C-g` in a successful search quits and restores point; in a failing one it goes back to the last match.
- `C-g` inside an unfinished key sequence is "C-x C-g is undefined", not "Quit".
- The size depends on the text: a search in `aa` needs more than 80 states, one in `a` 37.

## What went wrong on the way

- The first prefix model was **refuted** by its verification. The input mapper wrote `C-g` while Emacs still finished an
  `emacsclient` request, so it cancelled that request. The input mapper now waits until Emacs is idle.
- With `ret` among the inputs a minibuffer opens and its contents grow, which gave 121 outputs. `ret` was left out.

## Files

[emacs_input_mapper.py](emacs_input_mapper.py), [emacs_prefix_output_mapper.py](emacs_prefix_output_mapper.py),
[emacs_isearch_output_mapper.py](emacs_isearch_output_mapper.py), [learned_models/](learned_models), and [task.md](task.md). The task was
written after the runs, which were directed in chat; no agent has been given it.
