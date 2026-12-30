"""A reference for the selection experiment: the same inputs as `gimp_input_mapper.py`, on a plain set of pixels.

No GIMP, no sandbox. It states what the inputs should do: `all`, `none` and `invert` are the whole image, nothing and
the complement; `rect` replaces the selection by a rectangle, and `rect_add`, `rect_sub` and `rect_and` take the
union, the difference and the intersection with one; `grow` adds the pixels within one step (8 neighbours) that are
inside the image, `shrink` removes every selected pixel that has a neighbour that is not selected, the outside of the
image counting as not selected (GIMP's text says "on all sides"); `border` keeps the selected pixels that have an
unselected neighbour inside the image (the outside does not count: `all` then `border` is empty, as in GIMP).
Learning this input mapper and comparing its model with the GIMP model (`compare_models`) tells whether GIMP does what
this file says.

config: {"size": image side in pixels (default 8)}.
"""
from otchri.input_mapper import InputMapper, action


class Ref(InputMapper):
    def setup(self):
        self.size = int(self.config.get("size", 8))
        self.cells = set()

    def reset(self):
        self.cells = set()

    def _mask(self):
        n = self.size
        rows = ["".join("#" if (x, y) in self.cells else "." for x in range(n)) for y in range(n)]
        return {"mask": "/".join(rows), "error": None}

    def _rect(self, x, y, w, h):
        return {(i, j) for i in range(x, x + w) for j in range(y, y + h)}

    def _around(self, x, y):
        return [(x + i, y + j) for i in (-1, 0, 1) for j in (-1, 0, 1)]

    @action(doc="select the whole image")
    def all(self):
        self.cells = self._rect(0, 0, self.size, self.size)
        return self._mask()

    @action(doc="clear the selection")
    def none(self):
        self.cells = set()
        return self._mask()

    @action(doc="invert the selection")
    def invert(self):
        self.cells = self._rect(0, 0, self.size, self.size) - self.cells
        return self._mask()

    @action(doc="replace the selection by the rectangle at (2, 2), 4 pixels wide and high")
    def rect(self):
        self.cells = self._rect(2, 2, 4, 4)
        return self._mask()

    @action(doc="add the rectangle at (4, 4), 4 pixels wide and high")
    def rect_add(self):
        self.cells = self.cells | self._rect(4, 4, 4, 4)
        return self._mask()

    @action(doc="subtract the rectangle at (3, 1), 2 pixels wide and 5 high")
    def rect_sub(self):
        self.cells = self.cells - self._rect(3, 1, 2, 5)
        return self._mask()

    @action(doc="intersect the selection with the rectangle at (1, 1), 4 pixels wide and high")
    def rect_and(self):
        self.cells = self.cells & self._rect(1, 1, 4, 4)
        return self._mask()

    @action(doc="grow the selection by 1 pixel on all sides")
    def grow(self):
        inside = self._rect(0, 0, self.size, self.size)
        self.cells = {c for (x, y) in self.cells for c in self._around(x, y) if c in inside}
        return self._mask()

    @action(doc="replace the selection by its border, 1 pixel")
    def border(self):
        inside = self._rect(0, 0, self.size, self.size)
        self.cells = {(x, y) for (x, y) in self.cells
                      if any(c in inside and c not in self.cells for c in self._around(x, y))}
        return self._mask()

    @action(doc="shrink the selection by 1 pixel on all sides")
    def shrink(self):
        self.cells = {(x, y) for (x, y) in self.cells if all(c in self.cells for c in self._around(x, y))}
        return self._mask()
