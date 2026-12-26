from cryptocom_ops_hub import Settings, build_hub
from cryptocom_ops_hub.config import ensure_port_available


def serve() -> None:
    settings = Settings.from_env()
    ensure_port_available(settings.host, settings.port)
    app, snapshot = build_hub(settings)
    snapshot.start()
    research = app.extensions["cryptocom_research"]
    autobalancer = app.extensions["cryptocom_autobalancer"]
    vault = app.extensions["cryptocom_vault"]
    worker_pool = app.extensions["cryptocom_worker_pool"]
    worker_pool.start()
    research.start()
    autobalancer.start()
    vault.start()
    try:
        from waitress import serve as waitress_serve

        waitress_serve(
            app,
            host=settings.host,
            port=settings.port,
            threads=settings.waitress_threads,
        )
    finally:
        research.stop()
        autobalancer.stop()
        vault.stop()
        worker_pool.stop()
        snapshot.stop()


def main() -> None:
    serve()


if __name__ == "__main__":
    main()
