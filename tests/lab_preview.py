"""Synthetic browser fixture for the real Flask routes. Binds only container loopback."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.lab_plan import RULES, atomic, catalog, read, boundary, PERIOD
from kalshi_btc_lab.lab_worker import Session
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from kalshi_btc_lab.web import create_app


def fake(home, plan):
    end = boundary(utc_now())
    plan = dict(plan, start=utc_iso(end - timedelta(days=plan["days"])), end=utc_iso(end))
    with closing(Session(home, plan, end)) as run:
        for i, account in enumerate(run.accounts):
            for j in range(min(100, 96 * plan["days"])):
                stamp = end - j * PERIOD
                net = ".19"
                if j < 3 and account.key in (plan["baseline"], plan["challenger"]):
                    net = (".30", "-.10", "-.20")[j] if account.key == plan["baseline"] else "0"
                run.events[account.key][f"practice-{j}"] = dict(end=utc_iso(stamp), state="closed",
                    side="yes", qty="3", cost="2.81", fee=".03", price=".931", limit=".931",
                    filled=utc_iso(stamp-timedelta(minutes=5)), received=format((281 + round(float(net) * 100)) / 100, ".2f"), reason="market_settlement",
                    at=utc_iso(stamp-timedelta(minutes=5)), closed=utc_iso(stamp), net=net,gap=False)
        run.publish(end, False, end, end)
        return dict(run.status(), runs=[plan], can_finish=True)


def main():
    with TemporaryDirectory() as folder:
        base = Path(folder)
        config = LabConfig(data_dir=base, research_dir=None, auth_enabled=False, cookie_secure=False,
                           http_host="127.0.0.1", http_port=8107)
        config.ensure_directories()
        home = base / "sim"
        home.mkdir()
        (home / "inbox").mkdir()
        (home / "report").mkdir()
        for link, name in [("lab", "report"), ("lab-inbox", "inbox")]:
            (base / link).symlink_to(home / name)
        with closing(OperationalStore(config.db_path)) as store:
            app = create_app(config=config, store=store, parquet_analytics=ParquetAnalytics(config.parquet_dir))
            state = dict(id=None, finished=True, runs=[])
            def update():
                atomic(home / "report/status.json", dict(state, at=utc_iso(), rules=RULES, catalog=catalog()))
            update()

            @app.after_request
            def seed(response):
                if response.status_code == 202:
                    if state["id"] is None:
                        state.update(fake(home, read(home / "inbox/plan.json")))
                    else:
                        state["finished"] = True
                    update()
                return response

            app.run(host="127.0.0.1", port=8107, debug=False, use_reloader=False, threaded=False)


if __name__ == "__main__":
    main()
