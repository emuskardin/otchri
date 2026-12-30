"""Output symbols for the selection experiment: the selection mask of an 8 x 8 image.

`empty`, `full`, `rect X,Y WxH` for one solid rectangle (X, Y the top-left pixel), otherwise the mask itself, rows
separated by `/`, `#` selected, `.` not, `+` partly. A line GIMP printed about an error is added as `error: ...`.
"""


def abstract(raw):
    rows = raw["mask"].split("/")
    cells = [(x, y) for y, row in enumerate(rows) for x, c in enumerate(row) if c != "."]
    if not cells:
        symbol = "empty"
    elif all(c == "#" for row in rows for c in row):
        symbol = "full"
    else:
        xs, ys = [x for x, _ in cells], [y for _, y in cells]
        w, h = max(xs) - min(xs) + 1, max(ys) - min(ys) + 1
        solid = len(cells) == w * h and all(rows[y][x] == "#" for x, y in cells)
        symbol = f"rect {min(xs)},{min(ys)} {w}x{h}" if solid else "mask " + raw["mask"]
    return f"error: {raw['error']} -> {symbol}" if raw["error"] else symbol
