# GIMP: the selection of one image, and a known bug in `sharpen`

GIMP 2.10.38 (`gimp-console`), driven through its Script-Fu batch interpreter. The feature is the selection of one 8 x 8
image: an agent learns a Mealy machine of what replace, add, subtract, intersect, invert, grow, shrink, border and
feather do to it, and compares each model with an independent reference written from the documentation. Everything
except feather and sharpen behaves like the reference, in models of up to 196 states. One finding: `gimp-selection-
sharpen` cuts at 55, not at 127 as documented. It is already reported upstream as [GIMP issue
8593](https://gitlab.gnome.org/GNOME/gimp/-/issues/8593) (below).

## Setup

This demo is not a `record.sh` recording. It was run in an interactive Claude Code session that had a shell and was
directed step by step in chat: the session wrote [the adapter](gimp_adapter.py), two mappers and [a reference
adapter](ref_adapter.py) as files and called the Otchri tools through [drive.py](../drive.py), one JSON file of calls at
a time ([calls/](calls)). [task.md](task.md) is the task in the form the other demos use. It was written afterwards from
the adapter, the mappers and the call files; no agent was given it, and it has not been run.

`gimp-console -i -d -f -b -` (Script-Fu on stdin; no data, no fonts) runs inside bubblewrap: no network, no host files
(a read-only `/usr`, a private tmpfs `/tmp` that is also `HOME`), an empty environment. No input opens or saves a file.

- **Inputs**, each one Script-Fu call: `all`, `none`, `invert`, `rect` (replace by the rectangle at 2,2, 4 x 4),
  `rect_add` (add 4,4 4 x 4), `rect_sub` (subtract 3,1 2 x 5), `rect_and` (intersect with 1,1 4 x 4), `grow`, `shrink`,
  `feather` and `border` (1 pixel each), `sharpen`.
- **Output**: after every input the adapter reads the selection mask back, pixel by pixel. A command is done when GIMP
  has printed a marker, so no waiting window stands in for time. `reset` deletes the image and makes a new one (7 ms,
  against 2 s for a new process) and checks that its selection is empty.
- **Mappers.** `gimp_selection_mapper.py` is for hard-edged masks: `empty`, `full`, `rect X,Y WxH`, otherwise the mask
  (`#` selected, `.` not, `+` partly), rows joined by `/`. `gimp_values_mapper.py` is for feather: the exact pixel
  values in four classes, `.` 0, `-` 1 to 54, `+` 55 to 254 and `#` 255 (the cut of `sharpen`); `blocked, ` in front
  when the adapter refused the input.
- **The reference** (`ref_adapter.py`) runs the same inputs on a plain set of pixels: union, difference, intersection,
  complement, and `grow` and `shrink` by one step with the outside of the image not selected. No GIMP. "Equivalent"
  below is `check_model(kind='equivalent')`: both models give the same output on every word over the shared inputs. The
  reference is a reading of the documentation, so this says GIMP does what that reading says, not more.

To run it again (needs `bwrap` and `gimp-console` 2.10; the reference needs neither):

```bash
uv sync --all-extras
.venv/bin/python demo/drive.py demo/gimp/project demo/gimp/calls/g1.json   # learn and verify on GIMP: 10 states
```

Run again from this folder on 2026-12-23, `g1.json` learned 10 states and verified them (about 12 minutes on a loaded
machine). The reference is learned the same way with `ref_adapter.py` (the learning step of `g3.json`; no GIMP needed),
and the two models are compared with `check_model(kind='equivalent')` on the two job ids.

The run writes the Otchri project to `demo/gimp/project/` (ignored by git). `drive.py` replaces `$DEMO` in the call
files by this folder. Call files that check, replay or retract (`check_model`, `run_word(candidate=...)`,
`record_finding`) name jobs (`job_...`) and candidates (`c7`) of the original project, whose trace store is not
committed. They show what was asked; to run one on your own project, replace the ids by those of your run.

## Findings

### Set algebra and grow, shrink (KV)

| alphabet | GIMP states | check against GIMP | equivalent to the reference |
|---|---|---|---|
| `all none invert rect grow shrink` | 10 | verify, 2000 of 2000 tests | yes |
| `all none invert rect rect_add rect_sub rect_and` | 114 | verify, 11400 of 11400 | yes |
| `all none invert rect rect_add grow shrink` | 196 | 5880 of 5880 tests of the learning run, no separate verify | yes |

A verify job does not keep the limits of the learning job: the first verify of the 114-state model stopped at once,
because the model has more than the default 40 outputs, and was run again with `limits`.

What the models show:

- Replace, add, subtract and intersect with a rectangle, `invert`, `all` and `none` are exactly set algebra, in every
  state of a 114-state model.
- `grow` adds the 8 neighbours (a square, corners included) and stops at the image edge.
- `shrink` also trims the selection where it touches the image edge: `all` then `shrink` gives the 6 x 6 square at 1,1.
  GIMP's text for `gimp-selection-shrink` says "on all sides", so this is as documented. The GUI dialog has a "Shrink
  from border" option (the string is in the binary); the GUI was not run to see what its default does.
- Because of that, `shrink` after `grow` is not the inverse of `grow` for a selection that reaches the edge (a frame of
  width 2 grown and shrunk becomes a ring of width 1), while `grow` after `shrink` is the identity on the rectangle.
- A frame of width 2 along the image edge vanishes at the first `shrink`; the empty selection stays empty under `grow`
  and `shrink`, and `invert` of it is `full`.

### Border

| alphabet | GIMP states | check against GIMP | equivalent to the reference |
|---|---|---|---|
| `all none invert rect grow shrink border` | 14 | verify, 2800 of 2800 tests | yes |
| `all none invert rect rect_add border` | 126 | verify, 12600 of 12600 | yes |

`border` keeps the selected pixels that have an unselected 8-neighbour inside the image; the outside of the image does
not count (`all` then `border` is empty), unlike `shrink`, which treats it as unselected. Border is idempotent on its
own output. With `grow`, `shrink`, `rect_add` and `border` together the masks number in the thousands (3000 outputs were
not enough), so that alphabet was not learned.

The first reference model of the 126-state alphabet was learned with 20 walks per state and came out with 106 states;
comparing it with GIMP gave 6 "differences", all in the reference (its `invert` was not the complement of the mask
shown). With 150 walks per state it has 126 states and equals the GIMP model. Learning effort counts on both sides of an
equivalence check.

### Feather and sharpen

| step | result |
|---|---|
| first try, `all none invert rect feather sharpen`, classes cut at 127 | 6 states, 120 of 120 tests passed, **wrong for long words** |
| same, classes cut at 55, two long scenarios proposed | stopped as `unbounded_state`, cause `counter`, at 69 states |
| `max_feathers` 3 in the adapter, 30 walks per state | 22 states, 595 of 595 tests |
| verify of that, 200 walks per state | **verified**, 4422 of 4422 tests |

`feather` has a hidden counter. Feathering a 4 x 4 rectangle changes the class mask once and never again, so the first
model took `feather` as idempotent. But every further feather changes the values by a little: the value at the corner of
a hole rises by 1 each time, for 85 feathers, until nothing changes. Together with `sharpen` this is visible: `rect`,
`invert`, 80 feathers, `sharpen` gives a frame whose hole has lost its corners, 40 feathers do not. Random walks never
get that deep. Two scenarios of 60 and 90 feathers (`propose_scenarios`) made Otchri stop with `unbounded_state`, as it
should. The model above bounds the count in the adapter (`max_feathers`, default off): after three feathers `feather`
does nothing and the output says `blocked`, which also counts feathers on an empty selection (a property of this
adapter, not of GIMP).

The first model, which passed all its tests and was wrong, is kept in `calls/f1.out` as an example of why the
abstraction has to show what the next input needs.

### Finding: `gimp-selection-sharpen` cuts at 55, not at 127

The documentation says: "if the value is > 127, the new pixel is assigned a value of 255". Measured over feather counts
1 to 90: 55 and above became 255, 54 and below became 0, so pixels from 55 to 127 are selected. A plain Script-Fu
reproduction without the adapter, in a 16 x 16 image: `(gimp-image-select-rectangle img CHANNEL-OP-REPLACE 6 6 4 4)`,
`(gimp-selection-feather img 3)`, `(gimp-selection-sharpen img)`: eight pixels of value 66 become 255. 55 / 255 is about
0.21, the linear value of sRGB 0.5, so it looks like a 0.5 threshold on the wrong encoding (a reading; the upstream
report says only "a wrong value").

**Known upstream.** [GIMP issue 8593](https://gitlab.gnome.org/GNOME/gimp/-/issues/8593), "`Select > Sharpen` "grows"
the selection": feather then sharpen no longer restores the selection; it worked until 2.8 and is reported on 2.10.32
and 2.99. The page could not be fetched during the run (HTTP 406), so its status is not known; the text was supplied by
hand. Its steps, run on 2.10.38 through Script-Fu ([calls/f8_repro_8593.scm](calls/f8_repro_8593.scm), run it with
`gimp-console -i -d -f -b - < demo/gimp/calls/f8_repro_8593.scm`): a 400 x 40 image, rectangle 0,0,200,40, feather 100,
sharpen.

| after feather 100, row y = 20 | x = 199 | 200 | 222 | 223 |
|---|---|---|---|---|
| value | 129 | 126 | 55 | 53 |

After `sharpen` the first unselected x is 223, and a second feather 100 plus sharpen moves it to 246. That is the
report's "around x=223" and "23 px at each iteration", and it is the cut at 55 exactly (222 becomes 255, 223 becomes 0);
a cut at 127 would leave the edge at x = 200. So 2.10.38 still has it, and the documentation's "> 127" is wrong as well.
Bugzilla 791519 (duplicate 791512) is a different bug: Channel to Selection and channel combination went through a gamma
conversion, fixed for 2.10 in April 2018. It is the same family (selection masks linear, channels perceptual) but it
does not mention sharpen.

Candidates `c7` to `c12` (`repeat_differs` on `invert`, `feather`, `grow` and `shrink`) reproduced on GIMP and are
retracted as expected; the `feather` one is the adapter's own bound.

## Limits of this run

- One image size (8), one radius (1), `feather` bounded to 3 per run. Radii other than 1 and the border of feathered
  selections are not covered; `feather` and `border` together were not learned.
- Only the selection channel is read. Layers, undo and file formats are not touched. GIMP 2.10 has no undo call in the
  PDB (only `undo-freeze`, `undo-disable` and friends), so undo and redo cannot be driven from Script-Fu.

## What is in this folder

| file | what it is |
|---|---|
| `gimp_adapter.py` | the adapter; `config={"size": 8, "max_feathers": N}` |
| `gimp_selection_mapper.py`, `gimp_values_mapper.py` | the two mappers |
| `ref_adapter.py` | the reference adapter, no GIMP |
| `task.md` | the task in the form of the other demos, reconstructed after the runs; not the text the session was given, and not run |
| `calls/` | the call files and their outputs (paths shortened): `g*` set algebra, grow and shrink, `b*` border, `f*` feather and sharpen, `*_ref` on the reference. `f8_repro_8593.scm` is the Script-Fu reproduction |
| `learned_models/` | each model as text (per state: how it is reached, its moves and its self-loops) and as Graphviz `.dot`; `*_reference` are the reference models. `selection_basic_grow_shrink` (10 states), `selection_combine_modes` (114), `selection_combined_grow_shrink` (196), `selection_border_grow_shrink` (14), `selection_border_add` (126) and `selection_feather_sharpen_max3` (22). Written from the project's event log with [export_models.py](../export_models.py) |

The Otchri project of the run (traces, jobs and candidates) is not committed.
