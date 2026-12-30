# GIMP: the selection of one image

GIMP 2.10.38, driven through its Script-Fu interpreter. An agent learned what selection commands do to an 8 x 8 image and
compared the models with a reference written from the documentation. **One finding, known upstream:**
`gimp-selection-sharpen` cuts at 55, not at 127 as documented.

**Target:** the system's unmodified `gimp-console` (GPL-3.0-or-later), run as a separate process in a bubblewrap sandbox
without network. After every input the input mapper reads the selection mask, pixel by pixel. [ref_input_mapper.py](ref_input_mapper.py)
is the reference: the same inputs on a plain set of pixels, without GIMP.

## Results

| model `selection_*` | inputs besides `all none invert rect` | states | tests passed | same as the reference |
|---|---|---|---|---|
| `basic_grow_shrink` | `grow shrink` | 10 | 2,000 | yes |
| `combine_modes` | `rect_add rect_sub rect_and` | 114 | 11,400 | yes |
| `combined_grow_shrink` | `rect_add grow shrink` | 196 | 5,880, not verified again | yes |
| `border_grow_shrink` | `grow shrink border` | 14 | 2,800 | yes |
| `border_add` | `rect_add border` | 126 | 12,600 | yes |
| `feather_sharpen_max3` | `feather sharpen` | 22 | 4,422 | no reference |

- Combining rectangles is exactly set algebra in every state.
- `shrink` treats the outside of the image as not selected, so `all, shrink` leaves a 6 x 6 square. `border` does not.

**`feather` hides a counter.** A first model with 6 states passed all its tests and was wrong: each further feather changes
the pixels a little, for 85 feathers, and `sharpen` makes that visible. Two long scenarios showed it, and Otchri stopped
with `unbounded_state`. The input mapper now allows three feathers (`max_feathers`).

## `sharpen` cuts at 55

The documentation says that values above 127 become 255. In all measurements 55 and above became 255, and 54 and below
became 0. So feather and then sharpen makes a selection grow. This is
[GIMP issue 8593](https://gitlab.gnome.org/GNOME/gimp/-/issues/8593), reported for 2.10.32 and 2.99. Its steps give the
same numbers on 2.10.38: in a 400 x 40 image with a rectangle 200 wide, feather 100 and sharpen move the edge to x = 223.

**Not covered:** other image sizes and radii, `feather` together with `border`, layers and undo.

## Files

[gimp_input_mapper.py](gimp_input_mapper.py), [ref_input_mapper.py](ref_input_mapper.py),
[gimp_selection_output_mapper.py](gimp_selection_output_mapper.py), [gimp_values_output_mapper.py](gimp_values_output_mapper.py) (for feather),
[learned_models/](learned_models), and [task.md](task.md). The task was written after the runs, which were directed in
chat; no agent has been given it.
