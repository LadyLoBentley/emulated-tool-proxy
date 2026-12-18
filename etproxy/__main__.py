import logging

from .config import load
from .server import make_server


def main(argv=None):
    cfg = load(argv)
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s")
    srv = make_server(cfg)
    logging.getLogger("etproxy").info(
        "emulated tool proxy on http://%s:%d/v1 -> %s (from %s)", cfg.host, cfg.port, cfg.upstream_url,
        getattr(cfg, "upstream_url_source", "?"))
    import urllib.request
    if cfg.upstream_proxy:
        logging.getLogger("etproxy").info("using upstream proxy %s", cfg.upstream_proxy)
    elif urllib.request.getproxies():
        logging.getLogger("etproxy").info("using system/env proxy settings: %s", urllib.request.getproxies())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
