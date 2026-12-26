# Use every Paper page

[Handbook](README.md) · [Run your own copy](launch.md) · [Recipes](recipes.md) · [Use it from a script](script.md)

Paper plays Kalshi's 15-minute Bitcoin games with pretend money. It never sends an order. There are five pages: **My tests**, **Compare**, **Games**, **Research** and **Settings**. The **Light** or **Dark** button is at the top of each one.

The screenshots here use invented prices and results.

![My tests with the current game and two running tests](images/my-tests.png)

## The words

| Word | Meaning |
|---|---|
| Game | One 15-minute Kalshi market. Apex Live and some files still call it a round or a market. |
| Price to beat | Where Bitcoin started. Up wins if the average of the last minute is at or above it. |
| Contract | A ticket that pays $1 if you're right and nothing if you're wrong. |
| Recipe | A fixed set of rules for when to buy and sell. |
| Made or Lost | Money after fees. It always comes with the word, so color is never the only sign. |
| Not counted | Prices were missing for 5 seconds or more, so nobody can say what an order would have done. |

Blue is Up and plum is Down. Green and red only mean money made or lost.

## My tests · `/`

The top shows the current game: time left, Bitcoin compared with the price to beat, and what Up and Down cost. Dots mark what your tests bought. **Pop out** opens the same picture in a small window at `/round`. If no good price arrives for 5 seconds, it says that Up and Down prices have paused. A Bitcoin price older than 10 seconds shows its time instead of **Now**.

Below it, each test shows what it is doing now, its money and when it ends. Open one to see every game and why it bought or skipped.

### Test a recipe · `/tests/new`

1. Choose a recipe, the pretend money and how many contracts to try to buy.
2. Add up to three more recipes if you want them to share a game limit. Each keeps its own money.
3. Set the most the whole test may spend in one game, or leave it empty.
4. Read the example. It uses Kalshi's real fee and shows the win and the loss in dollars.
5. Choose **Start the test**. It begins with the next game.

You can test the [four recipes for calm prices](recipes.md#when-prices-are-calm). The cheap leaders and the five-minute favorites need no test, because each has an account that always runs.

Up to three tests can run at once, for 1, 7 or 30 days. **Stop after this game** lets a bought contract finish. **Run again** opens the form with the same settings.

The rules match a Live slot. A test sends at most one buy order per slot in each game. It never buys Up and Down in the same game. The full cost, the fee and Live's small rounding cushion must fit. The cushion is only set aside and never charged. A late start, an old price or an unusual fee means it skips.

| After a restart or missing data | What happens |
|---|---|
| The app restarts during a game | Money and trades are kept. That game is marked not counted, and the test won't buy again until the next one. |
| Kalshi closes or changes a game early, or the recorder's records can't be read | Like Live, the test drops any order it was about to send. If the game itself changed, it buys nothing more in it. The game is not counted. |
| The database wrongly calls the recorder's records read-only for an instant | Like Live, the test asks again at once and plays on. The game counts. |
| The app is off for a whole game | The test page counts it as a game that was not counted. |
| Kalshi's result is late | The money stays on hold for a day. After that the buy is marked unknown and its cost stays spent. |
| Nobody can say if an order filled | The game is not counted, even when its prices were complete. |
| The app's rules change | The test ends and keeps its record. Money in an open trade stays spent, because its result is never written down. Start a new one. |

### How pretend buys differ from real ones

A test sees the same offers Live sees, but it doesn't take them away from anyone. A real order can arrive later, fill less, or change the price. Treat a good result as a reason to look closer.

## Compare · `/compare`

![Everything, the list of all 33 recipes, with the best return first](images/compare.png)

| Section | Question | Address |
|---|---|---|
| Ranking | Which recipe made the most? | `/compare` |
| Everything | How is each of the 33 recipes doing? | `/compare/everything` |
| Fair test | Does one recipe beat another with the same money and games? | `/compare/fair` |
| Five-minute favorites | Does backing the leader late pay? | `/compare/favorites` |
| Cheap leaders | Does buying a cheap leader pay? | `/compare/value` |
| Buy now or wait | Is it better to buy now or name a lower price? | `/compare/wait` |

### Ranking

This ranks the four recipes that you can test yourself. A game counts only when all four could see clean prices, so the list is fair. A recipe needs 10 trades for the last day, or 50 for longer, before it gets a rank, and two recipes must qualify before anyone gets one. **Worst trade** is the biggest single loss. Choose a recipe to see its rules and last trades.

### Everything

One list with every recipe: the 17 cheap leaders, the 12 five-minute favorites and the four for calm prices. Choose a heading to sort by it, and again to flip the order. On a phone, use **Sort by** and **Flip the order**. It opens with the best return first.

- **Return** and **Biggest drop** are shares of the starting money, so a $100 account and a $2,000 account can sit side by side.
- **Last 24 hours** and **Last 7 days** add up finished trades only.
- A dash means there is not enough to measure yet. Dashes stay at the end whichever way you sort.
- Five-minute favorites and cheap leaders count new games only.

The accounts started on different days with different money, so this list never picks a winner. Use **Ranking** or a **Fair test** for that.

### Fair test

A Fair test gives all recipes the same money over the same games and picks one winner between the two you choose. To win, a test must run at least 7 days without being cut short, 90 of every 100 games must count, and each recipe needs 50 buys. Otherwise it says **No winner** and why. Money spent on trades whose results never arrived is shown apart from the totals.

- **Your shared setup** shows how up to four recipes did together with one wallet and a game limit.
- **How every recipe did in this test** opens the full list. Choose one to read its games.
- **Check a real trade** compares a trade you made with what the test did. The numbers you type stay on the page.
- **Start a Fair test** is at the bottom. Only one can run at a time. It runs beside your recipe tests, and neither changes the other.

### Five-minute favorites

Twelve $100 accounts back the leader with exactly five minutes left. Each uses a different gap and share of its money. **New games** and **Older recorded games** are separate experiments, so never add them together. A combination is worth attention when it is ahead in both with at least 30 finished games in each. **Download the evidence** saves a text file for an AI analyst. It sends nothing. See [how to use it](analysts.md#evaluate-five-minute-favorites).

### Cheap leaders

Seventeen $2,000 accounts buy the leading side when it costs less than it seems to be worth, and wait for the result. After every minute up to the 13th, the app works out how likely the leader is to win, from how far and how fast Bitcoin moves. [Every rule, reason and check](recipes.md#cheap-leaders).

- **The card at the top** shows the current game: who leads, what that side costs, the app's two estimates and which recipes want to buy.
- **Compare every recipe with Yardstick.** It buys every cheap leader. A recipe that stays behind it adds nothing.
- **Choose a recipe** for its rule, its money and its games, with the reasons that the app saw at each purchase.
- **They win and lose together,** because all of them trust the same estimate. A good run is one clue and not seventeen.
- A recipe needs 30 finished games before it gets a place in the list.

### Buy now or wait

Both sides see the same moment to buy. One buys right away. The other names a lower price and waits up to 10 seconds. The page shows which is ahead after fees, and what waiting missed or avoided. [How it works](recipes.md#how-buy-now-or-wait-works).

## Games · `/games`

This lists the games from the last 96 whose prices failed, and why. Choose one to see what each price reader saw and what your tests did. [What the reasons mean](quote-coverage.md).

## Research · `/research`

The top answers one question: **is there a winner yet?** The app looks for a better mix of recipes and then tries it on games it has never seen. [How the study works](research.md).

**What the AI analysts said** shows each morning's comments in plain words. Score them before you see the names. The analysts' saved answers are unchanged, and only the wording on the page is simpler. [How to compare analysts](analysts.md#how-to-compare-models).

## Settings · `/settings`

- **AI analysts:** turn each one on or off, or pause all of them. Every request costs real money from your account with that company. You also see what each has spent.
- **Look:** light chart paper or dark navy, remembered by this browser.
- **System check:** the website, the price recorder and each service on its own line, with what still works if one stops.
- **Your account:** sign out.

## When something is missing

Every page keeps working when a service stops. It says what is missing, since when, and what still runs. A page that can't be reached shows the last numbers with a warning. Tests keep running while the browser is closed and while the website restarts.

## Where the old pages went

Old bookmarks still work. The part after the `#` moves you to the new page.

| Old tab | New place |
|---|---|
| Current round `#today` | My tests |
| Practice recipes `#recipes` | Compare, Everything |
| Fair tests `#lab` | Compare, Fair test |
| Research `#research` | Research |
| Five-Minute Favorites `#favorites` | Compare, Five-minute favorites |
| Fee test `#maker-test` | Compare, Buy now or wait |
| Past results `#history` | Compare. The saved replays of retired recipes stay on disk. |
| More details `#details` | Settings, System check |
| Settings `#settings` | Settings |

The recorder still holds the old pages as a way back. They will be deleted after the new site has run cleanly for a week.
