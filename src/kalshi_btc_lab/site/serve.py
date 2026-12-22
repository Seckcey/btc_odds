"""Runs the website. It opens its own sign-in database, two inboxes and the analyst switches, and only reads the rest."""
from __future__ import annotations

import logging

from waitress import serve

from ..config import LabConfig
from ..http_common import DynamicTrustedProxyMiddleware
from ..storage import OperationalStore
from .app import create_site

LOG = logging.getLogger(__name__)


def build(config):
    if config.kalshi_api_key_id or config.kalshi_private_key_path:
        raise SystemExit("The site must not have a Kalshi key. Remove it from the site's settings.")
    # These sign-ins are kept apart from the recorder's database, so neither can hold the other up.
    store = OperationalStore(config.data_dir / "site" / "sign-in.sqlite3")
    proxy = (config.trusted_proxy or "caddy").strip() if config.trusted_proxy_count > 0 else None
    app = create_site(config, store, proxy_normalized_by_server=bool(proxy))
    if proxy:
        app.wsgi_app = DynamicTrustedProxyMiddleware(  # type: ignore[method-assign]
            app.wsgi_app, trusted_proxy=proxy, trusted_proxy_count=config.trusted_proxy_count,
            trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"})
    return app, store


def main(config=None):
    config = config or LabConfig.from_env()
    logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app, store = build(config)
    LOG.info("Serving the Paper site on http://%s:%s", config.http_host, config.http_port)
    options = dict(clear_untrusted_proxy_headers=False) if config.trusted_proxy_count > 0 else {}
    try:
        serve(app, host=config.http_host, port=config.http_port, threads=4, **options)
    finally:
        store.close()


if __name__ == "__main__":
    main()
