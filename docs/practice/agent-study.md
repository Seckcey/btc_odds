# A second researcher's experiment with round limits

[Handbook](README.md) · [Set up an offline copy](rehearsal.md) · [Earlier depth study](first-study.md) · [Research protocol](research.md)

**Finding** — A round limit can prevent an order. Clearing that limit still leaves price and timing checks to pass. In one synthetic example a cent made the difference between no second purchase and seven extra contracts. In the slower copy, a higher limit merely changed the reason the second purchase did not happen.

## What was decided before the run

Gemini Neon at Extra High selected the question, the seven caps, predictions and rejection conditions before receiving the simulated results. The operator launched a second six-service, networkless copy from the public repository, ran the approved offline replay in a disposable container using that build, and returned the numeric results to the researcher for interpretation. No production history, keys, paid in-app analyst requests, exchange calls or real orders were involved. This is a test of an independent handoff, not an extra permanent service.

| Item | Frozen choice |
|---|---|
| Source | [4c036b92f26005be3a37cf29a111bfad06d64090](https://github.com/Seckcey/btc_odds/commit/4c036b92f26005be3a37cf29a111bfad06d64090), 21 December 2026 |
| Independent sample | **One** synthetic 15-minute market, repeated with identical book receipts. Yes and No are mutually exclusive settlement branches. |
| Fixed inputs | $100 simulated wallet, 80% allocated equally to `settle` then `hold`, seven contracts requested in each slot at $0.92, both on the same side. |
| Single variable | Round limit in dollars. Use 7 as the control, then 8, 9, 10, 12, 13 and 15. |
| Paired conditions | Default travel of 250 ms with full depth, then the existing `stress` simulation with 1,500 ms travel and half depth. Both retain the pre-order checks. |
| Prediction | The first fill should stay fixed within each condition. After two normal fills the second slot should clear the cap at $9. If half depth means just one first fill, stress should clear at $8. The researcher expected an immediate increase in exposure at clearance, then a plateau. |
| Rejection | A first fill that varies by cap, a budget transition inconsistent with the actual first debit plus the second order's required reserve, or a missing fill after clearance would challenge the corresponding prediction. Check the fee and payout identities independently. |

## Results

The experiment used real simulator logic and made-up quotes. Each row groups only the listed caps. Filled quantities are **first + second**. Amounts include fees and rounding. All figures are simulated US dollars.

| Timing | Caps tested | Filled | Second state | Total fees | Net if Yes | Net if No |
|---|---|---:|---|---:|---:|---:|
| Normal | 7, 8 | 2 + 0 | `cap` | 0.010400 | +0.1496 | −1.8504 |
| Normal | 9, 10, 12, 13, 15 | 2 + 7 | `closed` | 0.046500 | +0.6735 | −8.3265 |
| Stress | 7, 8, 9, 10, 12 | 7 + 0 | `cap` | 0.036100 | +0.5239 | −6.4761 |
| Stress | 13, 15 | 7 + 0 | `recheck` | 0.036100 | +0.5239 | −6.4761 |

The normal result matched the $9 prediction. At that limit the second order added **$0.5239** to the Yes result and **$6.4761** to the magnitude of the No loss. Those are two conditional changes, with no probabilities attached. The division between them says nothing about how often either outcome occurs.

**The stress prediction failed.** At normal arrival the book briefly offered two contracts. By the later arrival it showed much more depth. Even after the haircut, all seven first-slot contracts filled. At the $8 cap, only $1.5239 remained available in stress. At $15, $8.5239 remained but the second order still did not execute. The second slot reported `recheck`. Spare capacity alone cannot predict a purchase.

## Reproduce the planned test

Set up a fresh [offline copy](rehearsal.md) and finish its steps 1 to 3. Run the following before you stop it. Results go to the private workspace and are independent of the running containers' data. Use a new workspace or preserve prior output files before repeating.

```bash
# step: cap-study
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  -e PYTHONPATH=/app/src:/app/tests -i "$PAPER_IMAGE" python - <<'PY' | tee cap-study.json
import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from test_discovery import root, design, execution, PLAN, OPEN, M
rows = []
with TemporaryDirectory() as folder:
    inputs = root.__wrapped__(Path(folder))
    for cap in (7, 8, 9, 10, 12, 13, 15):
        observed = {}
        for winner in ("yes", "no"):
            groups = design.scenarios(dict(PLAN, cap=cap), OPEN, OPEN, {})
            results = execution.replay(inputs, dict(M, result=winner), groups, lambda: None)["results"]
            for arm in ("100", "stress"):
                pair = results[arm]["events"]
                first, second = pair
                qty = [int(D(str(e.get("qty") or 0))) for e in pair]
                fee = sum(D(str(e.get("fee") or 0)) for e in pair)
                net = sum(D(str(e.get("net") or 0)) for e in pair)
                if winner == "yes":
                    observed[arm] = (qty, fee, net, second["state"])
                else:
                    q, f, yes, state = observed[arm]
                    assert (q, f) == (qty, fee)
                    assert yes - net == sum(qty) and -net <= cap
                    assert -net == sum(qty) * D("0.92") + fee
                    rows.append(dict(cap=cap, arm=arm, qty=qty, second=[state, second["state"]],
                                     fee=fee, yes=yes, no=net, unused=D(cap)+net))
print(json.dumps({"synthetic": True, "rows": rows}, indent=2, default=str))
PY
sha256sum cap-study.json > cap-study.sha256
)
```

Expected `cap-study.json` SHA-256 for this revision and formatting is `6a7f232d3fe23f9c205e3ba91f80a19d71f6af83e454fc5181471fe24014dbca`. The two states in `second` correspond to Yes and No. `unused` means cap minus purchase debits on this fixture. It is neither the wallet balance nor a realized gain.

## Follow-up after seeing the results

The original grid cannot distinguish a rounding allowance from the purchase amount. Gemini suggested checking the stress boundary to the cent. The operator also checked the normal boundary. This is an **exploratory diagnostic** on the same market, separate from the original prediction.

The [desk constraint](../../src/kalshi_btc_lab/lab_accounts.py) requires a full prospective debit of $6.4761 plus $0.01 and $0.0001 per contract, for $6.4868 in all. The first order counts only its actual debit. Therefore the expected minimums are $1.8504 + $6.4868 = $8.3372 for normal timing, and $6.4761 + $6.4868 = $12.9629 for slower timing. The plan accepts whole cents.

| Case | Observed before clearance | First tested cent that cleared | Recorded second orders | Filled |
|---|---|---|---:|---:|
| Normal | $8.32 and $8.33 both `cap` | $8.34 · `closed` | 1 | 7 |
| Stress | $12.95 and $12.96 both `cap` | $12.97 · `recheck` | 0 | 0 |

At $12.97, `changed` was true. The [replay](../../src/kalshi_btc_lab/discovery/execution.py) maps that flag to `missed_check`. A [pre-order check](../../src/kalshi_btc_lab/quiet_trials.py) can lapse or fail before any simulated order is made. These fields alone do not identify which quote or timing condition interrupted the check.

```bash
# step: cents
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  -e PYTHONPATH=/app/src:/app/tests -i "$PAPER_IMAGE" python - <<'PY' | tee cents.json
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from test_discovery import root, design, execution, PLAN, OPEN, M
rows = []
with TemporaryDirectory() as folder:
    inputs = root.__wrapped__(Path(folder))
    for cap, arm in (("8.32", "100"), ("8.33", "100"), ("8.34", "100"),
                     ("12.95", "stress"), ("12.96", "stress"), ("12.97", "stress")):
        groups = design.scenarios(dict(PLAN, cap=cap), OPEN, OPEN, {})
        result = execution.replay(inputs, dict(M, result="yes"), groups, lambda: None)
        first, second = result["results"][arm]["events"]
        rows.append(dict(cap=cap, arm=arm, first=first["qty"], state=second["state"],
                         orders=second["orders"], qty=second.get("qty") or "0",
                         signal=bool(second.get("signal")), changed=second["changed"]))
print(json.dumps(rows, indent=2, default=str))
PY
sha256sum cents.json > cents.sha256
cat cents.sha256
)
```

Expected `cents.json` SHA-256 is `8b8b8aa2d84c8e85d485f2734c3a6c3f2b3e0d9431e4042023a66bd8b0f681c9`. Record both hashes with the revision, image ID and original prediction. Then [stop the copy](rehearsal.md#4-stop).

## What to hand to a real-money app reviewer

Ask whether their own evidence separates a qualifying signal, available budget, a completed recheck, an order submission, a fill and a settlement. Propose measuring how often each transition fails on new, paired paper observations. Compare the actual first debit with the second order's prospective requirement. Report depth at **arrival**, the capital tied up, fees and losses alongside wins. Keep the seven-cap result and the later cent test labeled separately.

There is no basis here to change a monetary limit, predict returns or claim that stressed timing is better. One synthetic market offers no independent replication, no queue-position evidence and no information about real execution. Send the [review packet](research.md) for human assessment.
