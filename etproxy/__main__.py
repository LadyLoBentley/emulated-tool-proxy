import logging

from .config import load
from .server import make_server


def main(argv=None):
    cfg = load(argv)
    if cfg.check_only:
        print(f"genAI.mil address: {cfg.upstream_url}")
        print(f"  read from:       {cfg.upstream_url_source}")
        print(f"API key set:       {'yes' if cfg.upstream_api_key else 'no (will forward opencode apiKey)'}")
        print(f"proxy listens on:  http://{cfg.host}:{cfg.port}/v1")
        print(f"web proxy:         {cfg.upstream_proxy or 'system/env settings'}")
        print(f"CA file:           {cfg.ca_file or 'system default'}")
        return
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s")
    if "YOUR-GENAI-MIL-ENDPOINT" in cfg.upstream_url.upper():
        logging.getLogger("etproxy").warning(
            "the genAI.mil address looks like the example value (%s, from %s)",
            cfg.upstream_url, cfg.upstream_url_source)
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
