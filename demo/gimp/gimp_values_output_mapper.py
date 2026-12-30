"""Output symbols for the feather experiment: the selection of an 8 x 8 image with the values in four classes.

`.` is 0, `-` is 1 to 54, `+` is 55 to 254 and `#` is 255. 54 and 55 are where `gimp-selection-sharpen` cuts in GIMP
2.10.38 (measured: 54 and below becomes 0, 55 and above becomes 255; its documentation says 127), so the classes
keep what sharpen needs. A first version cut at 127, as documented, and the learned model was wrong for long words.
`empty`, `full`, `rect X,Y WxH` for one solid hard-edged rectangle, otherwise `mask` and the rows joined by
`/`. `blocked, ` in front: the input mapper's bound on feathers refused the input.
"""


def cls(v):
    return "." if v == 0 else "-" if v <= 54 else "+" if v < 255 else "#"


def abstract(raw):
    rows = ["".join(cls(v) for v in row) for row in raw["values"]]
    cells = [(x, y) for y, row in enumerate(rows) for x, c in enumerate(row) if c != "."]
    if not cells:
        symbol = "empty"
    elif all(c == "#" for row in rows for c in row):
        symbol = "full"
    else:
        xs, ys = [x for x, _ in cells], [y for _, y in cells]
        w, h = max(xs) - min(xs) + 1, max(ys) - min(ys) + 1
        solid = len(cells) == w * h and all(rows[y][x] == "#" for x, y in cells)
        symbol = f"rect {min(xs)},{min(ys)} {w}x{h}" if solid else "mask " + "/".join(rows)
    if raw.get("blocked"):  # the input mapper refused the input (its bound on feathers): the selection is unchanged
        symbol = f"blocked, {symbol}"
    return f"error: {raw['error']} -> {symbol}" if raw["error"] else symbol
