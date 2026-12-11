# Web shop: two planted state bugs, and two more

A small shop API ([app.py](app.py)): log in, add items to a cart, check out, pay, cancel, confirm, list orders. Two
state bugs are planted in it. The GIF at the top of the main README replays this session.

## Setup

The agent gets [task.md](task.md), the shop's OpenAPI description, a test account and the otchri MCP server.
Every query goes through Otchri. The agent writes its adapter and mapper in the recording's `agent/` folder.
The test suite keeps a separate hand-written adapter and mapper. [Shop test fixtures](../../tests/fixtures/shop)

To reproduce (needs Claude Code; takes about 2 minutes):

```bash
uv sync --all-extras
demo/shop/record.sh
uv run python demo/replay.py --project demo/shop/project/run-XXXXXX --out demo.gif
```

`record.sh` starts a local shop on a free loopback port and gives the agent its URL. The script prints the
recording directory under `demo/shop/project/`. Replace the example run path with the printed path.

## What is in this folder

The task, recorder, findings, and reference model live here. Each recording keeps its generated adapter, mapper,
traces, and transcript together in an ignored `project/run-*/` directory. Agent-written abstractions can produce
different model sizes. Compare the replayed findings to the ones below.

## Findings

The agent learned two features separately, as the playbook asks:

| feature | inputs | model |
|---|---|---|
| sessions | login[valid], login[wrong_pw], logout, orders, add_item | 2 states |
| order lifecycle | login[valid], add_item, checkout, pay, cancel, confirm, orders | 13 states |

Its first mapper (status code plus the error code or the order status) did not need refining. The stored traces
had two conflicts on `login`: the adapter's two password classes behave differently, so the agent split `login`
into `login[valid]` and `login[wrong_pw]`. A second job on the order lifecycle with 2.5 times the equivalence
budget and another seed gave the same 13 states.

It found both planted bugs and replayed each on the server:

1. **An order is confirmed without payment.** `login[valid], add_item, checkout, pay, cancel, add_item,
   checkout, confirm` ends in `200 order:confirmed` for an order that was never paid. Confirming an unpaid order
   otherwise returns `402 payment_required`. After a paid order is cancelled, the payment carries over to the next
   order. The property "every successful confirm needs a pay since the last checkout" fails on the model.
2. **A session survives logout.** `login[valid], logout, add_item` returns `201 cart`: after `200 signed_out`
   the same token still works for every action, and a second `logout` returns 200 too. In the sessions model,
   `logout` is a self-loop of the signed-in state.

It also found two bugs nobody planted, in the raw responses rather than the model (its mapper keeps only status
codes, so these are not states):

3. **Negative quantities are accepted.** `add_item(qty=-1), checkout, pay` creates and pays an order with a
   total of -12.5.
4. **Zero quantities are accepted.** `add_item(qty=0), checkout` creates an order with a total of 0, although
   checking out an empty cart is refused with `409 empty_cart`.

The session took 34 turns, about 2 minutes and 3,500 queries.

## Learned models

The 11-state reference model comes from an earlier recording that learned eight inputs together. The GIF shows
the later recording with separate session and order models. [Reference model text](learned_models/shop.txt) ·
[Graphviz model](learned_models/shop.dot)
