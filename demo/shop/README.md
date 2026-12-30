# Web shop: two planted bugs, and two more

A small shop API written for this demo ([app.py](app.py)): log in, fill a cart, check out, pay, cancel, confirm, list
orders. Two bugs are planted in it. The GIF in the main README shows this session.

The agent gets [task.md](task.md), the shop's OpenAPI description, a test account and Otchri, and no shell.

## Results

One session of about 2 minutes and 3,500 queries.

| model | inputs | states |
|---|---|---|
| [sessions](learned_models/sessions.dot) | `login[valid] login[wrong_pw] logout orders add_item` | 2 |
| [orders](learned_models/orders.dot) | `login[valid] add_item checkout pay cancel confirm orders` | 13 |

1. **An order is confirmed without payment** (planted). After a paid order is cancelled, the payment carries over to the
   next order: `login[valid], add_item, checkout, pay, cancel, add_item, checkout, confirm` ends in `200 order:confirmed`.
2. **A session survives logout** (planted). After `logout`, the same token still works for every action.
3. **Negative quantities are accepted.** `add_item(qty=-1), checkout, pay` pays an order of -12.5.
4. **Zero quantities are accepted.** `add_item(qty=0), checkout` creates an order of 0, although an empty cart is refused.

The agent saw 3 and 4 in the raw responses; its output mapper keeps only the status and the error code or order status.

## Run it

Needs Claude Code. The recorder starts the shop on a free local port and prints the recording's directory.

```bash
uv sync --all-extras
demo/shop/record.sh
uv run python demo/replay.py --project demo/shop/project/run-XXXXXX --out demo.gif
```

[shop_input_mapper.py](shop_input_mapper.py) and [shop_output_mapper.py](shop_output_mapper.py) are from one run. Another run writes its own.
