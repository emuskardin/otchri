# Web shop: two planted state bugs

A small shop API ([app.py](app.py)): log in, add items to a cart, check out, pay, cancel, confirm, list orders. Two
bugs are planted in it. The GIF at the top of the main README replays this session.

## Setup

The agent gets [task.md](task.md), the shop's OpenAPI description, a test account and the otchri MCP server.
It has no shell: every query goes through otchri. It writes the adapter and the mapper itself.
[adapter.py](adapter.py) and [mapper.py](mapper.py) here are the hand-written versions the tests use, not the
agent's.

To reproduce (needs Claude Code; takes about 2 minutes):

```bash
uv sync --all-extras
demo/shop/record.sh
uv run python demo/replay.py --project demo/shop/project --out demo.gif
```

`record.sh` starts the shop on 127.0.0.1:8765 for the session. Its output (trace store, the agent's files,
transcript) goes to `demo/shop/project/`.

## Findings

The agent learned an 11-state model of 8 inputs with its first, coarse mapper (status code plus the error code
or the order status): no refinement was needed. A second job with a larger equivalence budget (150 walks per
state of length 20) gave the same 11 states. It found both planted bugs and replayed each on the server:

1. **An order is confirmed without payment.** `login, add_item, checkout, add_item, pay, cancel, checkout,
   confirm` ends in `200 confirmed` for an order that was never paid. Confirming an unpaid order normally returns
   `402 payment_required`. After a paid order is cancelled, the next order can be confirmed without paying: the
   shop remembers "paid" for the user, not for the order. The property "every successful confirm follows a
   successful pay since the last checkout or cancel" fails on the model.
2. **A session survives logout.** `login, logout, add_item` returns `201 cart`: after `200 signed_out` the
   same token still works, for every action. In the model, `logout` is a self-loop in every signed-in state.

The session took 25 turns and about 3,200 queries.

## Learned model

[learned_models/shop.txt](learned_models/shop.txt) lists the model with the agent's state labels;
[shop.dot](learned_models/shop.dot) is the same model for Graphviz.
