"""Synthetic preview of the real practice dashboard, exclusively on loopback.

Run on the development VM with PYTHONPATH=src python tests/maker_preview.py.
No collector, exchange connection, credentials, or existing data is used.
The browser harness intercepts only the maker JSON endpoint with test fixtures.
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.web import create_app


def main() -> None:
    with TemporaryDirectory(prefix="apex-maker-preview-") as temporary:
        config = LabConfig(
            data_dir=Path(temporary) / "data",
            research_dir=None,
            auth_enabled=False,
            cookie_secure=False,
            http_host="127.0.0.1",
            http_port=8107,
        )
        config.ensure_directories()
        store = OperationalStore(config.db_path)
        try:
            app = create_app(
                config=config,
                store=store,
                parquet_analytics=ParquetAnalytics(config.parquet_dir),
            )
            app.run(host="127.0.0.1", port=8107, debug=False, use_reloader=False, threaded=True)
        finally:
            store.close()


if __name__ == "__main__":
    main()
