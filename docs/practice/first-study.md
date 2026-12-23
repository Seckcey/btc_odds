# First study — how much can an arriving order fill?

[Handbook](README.md) · [Set up an offline copy first](rehearsal.md) · [Research protocol](research.md)

**Synthetic result.** A seven-contract request filled two, four or seven contracts according to the depth available at arrival. The model with slower travel and half depth filled seven in all eight cases because it reached a different book. In every case the first purchase left insufficient room under the $7 round cap for a second full order.

## Question and method

Does the actual simulator cap fills at the amount displayed **at arrival** and carry that contracted exposure through the settlement outcome? Can the nominal stress run appear better simply because of timing?

Use the same synthetic tape from [the repository fixture](../../tests/test_discovery.py), plan, spread, decision logic, fee terms, clocks, starting cash and caps. Change only the displayed depth in one snapshot at 181.5 seconds. Compare each of the four settings with both possible final results, keeping each price sequence identical until settlement. The supplied market object gives the replay its synthetic result. No real exchange outcome is used. These eight replays represent one constructed opportunity with counterfactuals. They do not give eight independent observations.

Run this in an [offline copy](rehearsal.md) after its step 3. The container uses the same image, no network and no runtime volume. It creates disposable copies of the test fixture. Only the result and digest are written on the host.

```bash
# step: sensitivity
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  -e PYTHONPATH=/app/src:/app/tests -i "$PAPER_IMAGE" python - <<'PY' | tee depth-study.json
import gzip, json
from pathlib import Path
from tempfile import TemporaryDirectory
from test_discovery import root, design, execution, PLAN, OPEN, M, snapshot, tape
def run(available, winner):
    with TemporaryDirectory() as folder:
        inputs = root.__wrapped__(Path(folder))
        book, = (inputs / "raw").rglob("orderbook_ws.jsonl.gz")
        rows = list(tape())
        match = snapshot(181.5, size="2")["received_at_utc"]
        indices = [i for i, r in enumerate(rows) if r["received_at_utc"] == match]
        assert len(indices) == 1
        rows[indices[0]] = dict(snapshot(181.5, size=str(available)),
                                eval_gate_mono_ns=15, adapter_mono_ns=10)
        with gzip.open(book, "wt") as out:
            for row in rows:
                out.write(json.dumps(row) + "\n")
        specs = design.scenarios(PLAN, OPEN, OPEN, {})
        res = execution.replay(inputs, dict(M, result=winner), specs, lambda: None)["results"]
        first, second = res["100"]["events"]
        return dict(winner=winner, depth=available, qty=first["qty"], fee=first["fee"], net=first["net"],
                    second=second["state"], stress=res["stress"]["events"][0]["qty"])
print(json.dumps({"synthetic": True, "results": [run(n, w) for w in ("yes", "no") for n in (2, 4, 7, 500)]}, indent=2, default=str))
PY
sha256sum depth-study.json > depth-study.sha256
)
```

## Expected receipts

The first slot is a Yes purchase at $0.92. The second slot is checked after that purchase. Compare the full-precision amounts before rounding to dollars and cents in the UI.

| Available in the changed frame | Filled | Total fee including rounding | Net if Yes | Net if No | Second slot | Stress fill |
|---:|---:|---:|---:|---:|---|---:|
| 2 | 2 | $0.010400 | +$0.1496 | −$1.8504 | `cap` | 7 |
| 4 | 4 | $0.020700 | +$0.2993 | −$3.7007 | `cap` | 7 |
| 7 | 7 | $0.036100 | +$0.5239 | −$6.4761 | `cap` | 7 |
| 500 | 7 | $0.036100 | +$0.5239 | −$6.4761 | `cap` | 7 |

These numbers were produced by the Practice image on 21 December 2026, starting at [the activation revision](https://github.com/Seckcey/btc_odds/commit/81678d3ed27bf73a9246a1f27608e7ff84c577b4). The exact `depth-study.json` SHA-256 was `0141acc9bccc348ba1666581b4d2b27697e788aeaa20765ee410892197f8ee91`. Reformatting JSON changes that digest. Preserve your own commit, image ID and result.

### Checks and follow-up for the owner

- At fixed depth, fees and filled quantity must be identical under both outcomes. Compute the difference between Yes and No net. It must equal the number filled in dollars. A discrepancy would suggest settlement leakage, a duplicated fee or an accounting issue.
- Check that the second slot is blocked under the cap even when the first fills only two. The next full order must fit before it is sent. Changing the cap would answer a different question.
- Do not assume slower execution always worsens a fill. Arrival moved beyond a temporary dip. A larger fill increased gains on the winning branch and losses on the losing branch.
- A useful next investigation is to predeclare a paired comparison on new, well-recorded paper rounds. Count changes in arrival depth, missed fills, adverse fills and net differences under both timings. Report missing observations separately. Before drawing any conclusion about a real-money system, the owner would need independent evidence about its actual timing and fill behavior. This experiment suggests what to measure. It establishes no trading advantage.
