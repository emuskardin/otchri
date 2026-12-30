Use the otchri MCP server to learn Mealy machines of the selection of one image in GIMP 2.10 (`gimp-console`), and check
them against GIMP's documentation of the selection procedures. Look for behaviour that the documentation does not
describe or contradicts.

Run `gimp-console -i -d -f -b -` (no interface, no data, no fonts; Script-Fu on stdin) inside bubblewrap, so that it has
no network and no host files: `bwrap --unshare-all --die-with-parent --new-session --clearenv`, a read-only bind of
`/usr` with the usual symlinks, `/proc`, `/dev`, and a private tmpfs `/tmp` that is also `HOME`. Nothing is read or
written outside the sandbox, and no input opens or saves a file.

The input mapper makes one 8 x 8 RGB image. Every input is one Script-Fu call on it. After every input the input mapper reads the
selection mask back, `(car (gimp-selection-value img x y))` for every pixel, a value from 0 to 255. A call is done when
the interpreter has printed a marker that the input mapper sends after it, so that no waiting window stands in for time.
Reset does not start GIMP again (a new process takes about 2 s): it deletes the image, makes a new one, and checks that
its selection is empty. Start GIMP again after a fault (no answer, or the process died) and raise it, so that it never
becomes an output symbol. The config is `{"size": 8, "max_feathers": N}`; `max_feathers` is explained below.

Inputs, each one Script-Fu call (the rectangles are given as x, y, width, height):

- `all`, `none` and `invert`: select everything, clear the selection, invert it
- `rect`: replace the selection by the rectangle 2, 2, 4, 4
- `rect_add`: add the rectangle 4, 4, 4, 4 (`CHANNEL-OP-ADD`); `rect_sub`: subtract the rectangle 3, 1, 2, 5
  (`CHANNEL-OP-SUBTRACT`); `rect_and`: intersect with the rectangle 1, 1, 4, 4 (`CHANNEL-OP-INTERSECT`)
- `grow`, `shrink`, `feather` and `border`: `gimp-selection-grow`, `-shrink`, `-feather` and `-border`, each by 1 pixel
- `sharpen`: `gimp-selection-sharpen`

Output mappers. For hard-edged masks: `empty`, `full`, `rect X,Y WxH` for one solid rectangle, otherwise the mask as rows of
`.` (not selected), `#` (selected) and `+` (partly selected), the rows joined by `/`. Where `feather` is an input, group
the exact values in four classes at the thresholds that the documentation names: `.` for 0, `-` for 1 to 127, `+` for
128 to 254 and `#` for 255, and put `blocked, ` in front when the input mapper refused the input.

Write a second input mapper, the reference, from the documentation alone: the same inputs on a plain set of pixels (union,
difference, intersection and complement for the rectangles, `invert` and `all`; `grow`, `shrink` and `border` by one
pixel), with no GIMP. Where the documentation is silent, for example at the edge of the image, say what you assumed.
Learn it with the same output mapper and compare its model with GIMP's with `compare_models`. A difference is
either GIMP or your reading of the documentation; find out which with `query_sul` on both. A model learned with too few
walks per state can be wrong on either side, so give both the same effort.

Experiments, each from reset. Models with a few hundred states are expected for the larger alphabets: raise `limits`
(`max_states`, `max_outputs`) and use `workers`.

1. `all none invert rect grow shrink`
2. `all none invert rect rect_add rect_sub rect_and`
3. `all none invert rect rect_add grow shrink`
4. `all none invert rect grow shrink border`, and `all none invert rect rect_add border`
5. `all none invert rect feather sharpen`

Before learning the first, say briefly which states you expect, and check the learned model against that. Verify the
models with a larger test (`start_learning(verify=...)`). A verify experiment does not keep the limits of the learning
experiment: pass them again.

Documented behaviour to check: `rect_add`, `rect_sub` and `rect_and` are set union, difference and intersection; `grow`
and `shrink` change the selection by one pixel on all sides; `border` replaces the selection by its border; `feather` is
a Gaussian blur of the selection mask; and `sharpen` makes the selection hard-edged: the documentation says that a pixel
with a value above 127 becomes 255. If Otchri reports a counter that grows (`unbounded_state`), propose scenarios with
long sequences of the input in question (`propose_scenarios`) to confirm it, then bound it in the input mapper through the
config (`max_feathers`: after that many feathers since reset, `feather` does nothing and the output says `blocked`) and
say so in your report. When you find a difference from the documentation, reproduce it with
`query_sul(suspected_bug=...)` and measure it: what does GIMP do, over a range of inputs?

Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the input mapper's temporary
directories.

Finish with a short report: per experiment, the size of GIMP's model and of the reference, which are verified, whether
they are equivalent, and each behaviour that differs from the documentation, with its input sequence and what GIMP does.
