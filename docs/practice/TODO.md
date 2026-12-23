# Apex Odds Paper to-do list

[Handbook](README.md) · [Quote coverage](quote-coverage.md) · [Research methods](research.md)

## Next development cycle

These are plans for Paper. Nothing on this list changes a running test or places a real order.

- [x] [Test one recipe with the same controls as a Live slot](dashboard.md#test-a-recipe--testsnew)
- [x] [Have Opus 5.6 walk through every page and simplify the tabs](page-review.md)
- [ ] [Save ticket prices, odds and the distance from the target](#record-price-and-odds-history). Next, as its own release
- [ ] Delete the old pages from the recorder after the new site has run cleanly for a week
- [x] Shorten the pauses in live prices while the recorder archives a finished game, and stop it from re-reading every trade archive when it starts. Built. It takes effect at the next recorder restart

The first two items have been live since December 22, 2026. See [how to use every page](dashboard.md).

## Record price and odds history

Use these measurements to discover and compare new 15-minute Bitcoin recipes. Requested December 21, 2026. Collection is still planned.

### What to save

Keep the history of what one Up contract and one Down contract cost as offers change. Also build a synchronized observation at the opening and every **30 seconds** throughout the game, including the last 30 seconds before close. Use the same sample time for every column so a researcher can compare games at the same point.

| Measurement | What a future study should be able to reconstruct |
|---|---|
| Game and time | Market identifier, scheduled open and close, sample time in UTC, seconds elapsed and seconds remaining. |
| Price to beat and price now | Both Bitcoin values in dollars, when each became available and the first time the target was known. |
| Distance from the target | Current Bitcoin price minus the price to beat, in dollars and percent. Keep the sign and the absolute distance. |
| Cost per ticket | Up and Down purchase prices in cents per contract at each sample, alongside the full history of price changes. Keep the best selling price and last trade separate. |
| Up and Down odds | Both market percentages at the same sample time, the source and calculation used for each. Distinguish displayed odds, estimates from quotes and any model forecast. Preserve missing values. |

### Additional measurements worth collecting

- Record the spread between buy and sell prices, quantities available at the best prices, depth at several prices and the estimated average fill, fees and slippage for several order sizes. These help test whether a simulated recipe could actually get the price it saw.
- Count trades and contracts exchanged over the prior 30 and 60 seconds. Record buy and sell pressure when the feed identifies it, price changes, recent volatility, the round’s high and low so far, time on each side of the target and how often the price crossed it.
- Track the rolling settlement average when available, the number of observations contributing to it, and its distance from the target. Keep the current index price separate from that average.
- Save source time, local receipt time, quote age, longest pause, missing or stale samples, sequence breaks, reconnects, delayed openings, late target publication and each reader’s coverage. Keep failed games in the coverage record.
- Store the final settlement value, winning side, outcome publication time and simulated returns after costs separately. Join those results later so that a new recipe cannot see the answer early.

### How to check the future work

Reconstruct a whole game from saved history. For every 30-second sample, show the prices, gap and percentages a person could have known at that instant. Include examples with a late target, a one-sided market and a gap of five seconds or more. If the target is missing, retain the available quotes and leave the target and gap unknown. Never fill an earlier observation with information that arrived later. Verify coverage, storage growth, replay speed and quote recording under heavy activity before using these measurements in a study.
