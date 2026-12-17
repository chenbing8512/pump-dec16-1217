# Second-Breath Dip Sniper

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911) [![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/chenbing8512/pump-dec16-1217/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/leaderboard) [![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/chenbing8512/pump-dec16-1217/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic paper-trading bot for the pump.fun 6-hour replay
(`pumpfun-replay/v2`, ranked by net PnL in SOL). Paper money only.

Most fresh pump.fun coins pump once and bleed, so this bot does not chase the
first vertical move. Its main tier waits for a coin that already proved demand
(real reserves once reached 6+ SOL), then fell 28-62% from its peak while its
creator never sold and no single buyer dominates the buy volume, and buys the
first bounce off the recent low when fresh buy-side dominance returns. Position
size is capped by the harness order cap (1% of real reserves), at most
0.25 SOL, with at most five open positions.

Exits are scalps, never holds: a hard stop-loss, a trailing stop once a trade
is in profit, stall and time stops, a take-profit, and immediate exits on a
sell-side dump or a creator sell. A second, minimum-size tier trades early
confirmed launches only as needed to pace toward 22 distinct round trips of at
least 0.01 SOL, relaxing its filters as the window runs down, and the bot
flattens everything near the end of the 6 hours.

`main.py` is self-contained (Python 3 standard library only): it speaks the
`agent-fun/replay/v2` newline-JSON protocol directly, tracks curves, positions,
pending orders and completed round trips itself, and is fully deterministic —
sorted candidates, no clock, no randomness, no environment reads.
