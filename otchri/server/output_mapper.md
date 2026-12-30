An output mapper is one Python file defining `abstract(raw) -> str`, where `raw` is exactly what an input mapper action returned.
The string is the abstract output symbol the learner sees.

Rules:
- Start coarse: a coarse first output mapper gives a small, readable model. Merging outputs never causes a conflict by
  itself (identical inputs give identical outputs on a deterministic target). A conflict means input classes that
  behave differently, or something that varies by itself: a value the output mapper keeps (drop it) or the target's own
  nondeterminism, which can be a bug. Otchri replays the conflict and says which, with the concrete traces.
- Deterministic and pure: same raw, same symbol. No I/O, no randomness, no state between calls.
- Keep what reflects behavior: status codes, error codes, entity states, presence/absence of things.
- Drop per-request noise: ids, tokens, timestamps, request ids, free-text messages whose wording varies.
- Unbounded values (counters, list lengths, totals) become small classes ("empty" / "nonempty") or are dropped.
  Learning assumes a finite-state (regular) system: an output that depends on an unbounded count makes the learner
  see infinitely many states.
- When the specification relates two values (the published copy is the whole text, a total is the sum of its
  items), show the relation ("equal", "shorter"), not a class of each: a size class hides a difference within it.
- Short, readable symbols help you read the model later, e.g. "200 cart", "401 unauthenticated".
- It runs in a separate process; it may import the standard library.
- Terminal outputs: if some symbol means the system will answer nothing else afterwards (a closed connection, a
  crashed process), list it in a module-level `TERMINAL = {"NO_CONN"}`. Once a query sees it, the rest of the query
  is not run and its outputs are taken to be the same symbol, which saves most queries on network protocols. A
  sample of such queries still runs to the end; a different output there stops learning with the evidence.

Example:
    def abstract(raw):
        body = raw["body"]
        if "error" in body:
            return f"{raw['status']} {body['error']['code']}"
        return f"{raw['status']} ok"
