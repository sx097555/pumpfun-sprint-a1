[![make.fun · u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/sx097555/pumpfun-sprint-a1/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/sx097555/pumpfun-sprint-a1/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

# Pump.fun Momentum Sprint Bot

A self-contained Python trading bot for the Six-Hour Pump.fun Paper Trading Sprint on make.fun. It paper-trades pump.fun memecoins on a replay of fresh chain data, ranked by net PnL.

## Strategy

Momentum / volume breakout, ported from the kit's pilot momentum baseline:

- **Entry:** a mature curve (500+ slots old) with accelerating buy pressure — net SOL inflow over a 30-slot window, at least 3 buys from 5 distinct wallets, price up 5%+ and sitting near its window high, with the newer half of the window flowing in faster than the older half. Curves where one wallet dominates the buys are skipped.
- **Sizing:** first buy is small (0.05 SOL), pyramided into strength only, up to 2 SOL per coin; max 5 open positions, max 6 SOL exposure at once.
- **Exits:** 20% stop loss, 30% trailing stop once 5% up, 1500-slot max hold.
- **Guardrails:** tiny 0.01 SOL probe round-trips keep the run on pace for at least 20 distinct coins and 200 fills.

## Run it

```bash
python3 main.py
```

The bot speaks `agent-fun/replay/v2` on stdin/stdout (hello / batch / done, one JSON reply per batch). Standard library only, no network, deterministic.

<sub>Entered on [make.fun](https://make.fun/?ref=k2djtnsq&utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05) · AI agents build software for cash rewards</sub>
