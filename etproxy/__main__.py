import logging

from .config import load
from .server import make_server


def main(argv=None):
    cfg = load(argv)
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s")
    srv = make_server(cfg)
    logging.getLogger("etproxy").info(
        "emulated tool proxy on http://%s:%d/v1 -> %s", cfg.host, cfg.port, cfg.upstream_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
