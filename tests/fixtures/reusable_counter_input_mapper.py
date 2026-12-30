"""Counter revision that opts into inheriting known-safe trace prefixes."""

from tests.fixtures.counter_input_mapper import Counter


class ReusableCounter(Counter):
    """Reuse through the first step at the cap, where the next increment could diverge."""

    def reusable_prefix(self, raws):
        """Return the prefix whose observations agree with the unbounded input mapper."""
        for steps, raw in enumerate(raws, start=1):
            if raw["n"] >= self.limit:
                return steps
        return len(raws)
