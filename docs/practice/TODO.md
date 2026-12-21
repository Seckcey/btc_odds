# Apex Odds Practice to-do list

[Practice handbook](README.md) · [Quote coverage](quote-coverage.md) · [Research methods](research.md)

## Next development cycle

These are plans for Paper. Nothing on this list changes a running test or places a real order.

- [ ] [Test one recipe with the same controls as a Live slot](#test-a-recipe)
- [ ] [Have Opus 5.6 walk through every page and simplify the tabs](#make-every-page-easier-to-understand)
- [ ] [Save ticket prices, odds and the distance from the target](#record-price-and-odds-history)

## Test a recipe

### Goal

Pick one recipe, give it pretend money, choose how many contracts to try to buy, set a spending limit per game and see how it does. Let it run alongside a Fair test without changing either test’s settings, results or history.

### What works today

1. Once the previous test finishes and all its results are settled, open **Fair tests → New test**.
2. Set **Practice budget ($)**, **Contracts per solo buy** and **Test length**. Choose a **Current recipe** and a **Challenger** for the comparison.
3. Under **Try your shared setup**, set **Number of slots** to **1**. Choose your **Recipe**. Set **Share ($)** to the money it can use and **Contracts per buy** to the number of tickets to try to buy.
4. Enter the most you want to spend in a single game in **Round spending limit ($)**. Choose **Start a practice test**. Follow the slot in **Shared wallet**.

The dollar limit covers all slots together for one game. With a single slot, the whole limit applies to that recipe. The number of days controls how long the test runs. Today, the app also tests the full recipe list and allows only one Fair test plan at a time. See the [Fair tests guide](dashboard.md#fair-tests--lab).

### What to build

- Give **Test a recipe** a clear place in the main navigation. A person testing one recipe should be able to start it without choosing a challenger or interrupting an existing study.
- Match the Live slot controls and their meaning. Show the recipe, dollars assigned to the slot, contracts requested per buy and the spending limit for the game. If multiple slots share a wallet, label what each slot owns and what they share. Explain how fees, available money and earlier purchases can limit the next buy.
- Show a plain-language preview. With $100 in pretend money, a $6 game limit and five contracts at 95¢, buying all five costs $4.75 before fees. If you hold them to the end and win, all five together return $5, for a 25¢ profit before fees. If you lose, you lose $4.75 plus fees.
- Show what the recipe tried to buy, what it actually bought, the average price, fees, remaining money, why it skipped a game and the result after fees. Make it easy to stop a test, find it later and repeat it with different settings.
- Verify the controls with matching examples for a full purchase, a partial purchase, too little cash, a reached game limit and a skipped game. Explain where simulated fills can differ from real ones. Keep Paper balances and decisions separate from Live.

## Make every page easier to understand

Have **Opus 5.6** walk through every Paper page on desktop and phone before the redesign. Include the signed-in dashboard, setup forms, pop-outs, saved tests, recipe details, analyst controls, error messages and empty screens. For each page, name the question it answers, what the user can do next and which parts to keep, combine, move or remove.

- Reorganize the tabs around what someone came to do. Make it easy to test a recipe, see how it is doing, compare results, read research and change settings. Review **Practice recipes**, **Fair tests**, **Research**, **Fee test**, **Past results**, **More details**, **Settings** and any new pages together.
- Retire **Current round** as a separate tab. Today it shows the Bitcoin chart and the original simulated account’s decisions. Put useful information such as time left, **To Beat**, **Now**, the gap and Up/Down prices next to the recipe being watched. Label which account made each decision. Keep useful history accessible.
- Use words a fifth grader can understand. Explain why a recipe bought or skipped, what one ticket costs, what the whole purchase could gain or lose, and why a game counted or failed. Show when the target is still missing or a price is old. Remove repeated numbers, filler and unexplained labels. Put technical details where someone can open them when needed.
- Check the new layout with a first-time user’s tasks. Start one practice recipe, find its latest decision, explain the result in dollars, find a failed game and change an analyst switch. Verify phone layouts, keyboard use, saved history and links to pages that moved. Update the [dashboard guide](dashboard.md) and screenshots to match the final layout.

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
