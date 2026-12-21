# Pump Sprint Dec 21

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/imusic-487/pump-sprint-dec21/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/imusic-487/pump-sprint-dec21/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

A deterministic paper-trading bot for make.fun's Pump.fun 6H Paper Sprint
(Dec 21), speaking the `agent-fun/replay/v2` protocol: it reads a `hello`
line, then one `batch` per slot, and replies with its `orders` for that
slot.

## Strategy

Two sleeves, both long-only and sized under the per-order reserve cap:

- **Capitulation dip**: when a bonding curve that still holds at least
  20 SOL of real reserves has fallen 25–60% over roughly the last 120
  slots and buy prints are coming back, take a 0.25 SOL position and
  leave on a +15% take-profit, a trailing stop, a −12% stop, or a
  300-slot time stop.
- **Qualification**: small 0.0125 SOL trades on fresh, buy-dominated
  curves until 24 distinct coins have a round trip, so the guardrail
  (20 coins with ≥0.01 SOL round trips) is met early and cheaply, with
  tight take-profit / stop / time-stop exits.

No randomness, no network, no clock: the same input always produces the
same orders.

## Run

```sh
python3 main.py   # reads hello/batch lines on stdin, writes replies on stdout
```

## License

MIT — see [LICENSE](LICENSE).
