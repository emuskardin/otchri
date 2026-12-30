Rules:
- One file, exactly one `InputMapper` subclass, and at least one action method. Use `@action` or `@action()`
  for default metadata, and `@action(...)` to set a name, description, or parameter classes.
- reset() must restore the target's initial state AND clear per-query state kept on self.
- Each decorated method is one abstract input. Return the raw observation (JSON-serializable): status, body,
  relevant headers. Do NOT abstract or filter here; the output mapper does that later, re-appliable to
  stored traces.
- Behave like a real client: keep the credentials/ids you were given and keep using them (e.g. still
  send the old token after logout); that is how state bugs become observable.
- Target settings (base URL, credentials) go in `config`, passed to set_input_mapper, read via self.config.
- When an input takes a value that may matter (a quantity, a role, a file content, a payload), declare
  its classes with @action(params=...) instead of hard-coding one value: Otchri draws a class per
  step, stores it, and reports a conflict when classes behave differently, which you resolve with
  input_partitioning(split=...).
- Fix every constant to its abstract input: an input sends the same value each time it runs. Entities
  of one kind each get their own constants and their own inputs: with two clients, one logs in as
  client_username_1 and the other as client_username_2, with inputs subscribe_client_1,
  subscribe_client_2, and so on. A value that must be new on every call (a new account name) comes
  from a parameter class whose value is a callable.
- Keep the system finite-state as the abstraction sees it (learning assumes a regular language). An
  input whose effect depends on how often it ran, or that must be balanced by another (add/remove,
  push/pop), makes behaviour counter-like or context-free, and the model never converges.
- When diagnose_growth confirms a counter or nesting the input mapper must bound (a count of observed
  values: a term, a lag, a depth), track it on self and, past a small bound (2 or 3), return a raw
  observation saying the input was not taken, without sending it to the target. Load the new version
  with same_as and override reusable_prefix(raws) -> int: the number of leading steps of an old trace
  before the bound is reached. Otchri then reuses every old trace up to there.
