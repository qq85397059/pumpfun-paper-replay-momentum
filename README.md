# Confirmed Early Momentum (pump.fun paper replay)

Deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
(`agent-fun/replay/v2`) harness. Paper money only; no network, no wallet,
no real funds.

Strategy (`main.py`, Python 3.13, standard library only):

- Tracks each coin from its CreateEvent: distinct buyers, buy/sell SOL
  flow, creator buys/sells, and price versus the create price.
- Enters only young coins with broad buy-dominated flow, a creator who
  bought a moderate amount and has not sold, no single buyer dominating,
  price up 5%-150% from create, and enough real reserve that the
  harness order cap (1% of real reserve) allows a useful stake.
- Sizes entries at up to 0.15 SOL (cap permitting), at most the harness
  position limit, and exits whole positions on take-profit (+22%),
  stop-loss (-8%), trailing give-back after a +12% run, a ~8-minute
  time stop, or sell-dominated flow while not in profit.
- Fully deterministic: no clock, no randomness, insertion-order scans.

`vendor/makefun_bot.py` is the make.fun Python SDK shim from the
competition kit, vendored unchanged.
