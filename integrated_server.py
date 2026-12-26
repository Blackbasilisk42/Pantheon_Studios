import os
from contextlib import ExitStack

from waitress import serve
from werkzeug.middleware.dispatcher import DispatcherMiddleware

from hub_server import app as studio_app, start_scheduler, stop_scheduler
from ops_hub.cryptocom_ops_hub import Settings, build_hub


def main() -> None:
    settings = Settings.from_env()
    ops_app, snapshot = build_hub(settings)
    application = DispatcherMiddleware(studio_app, {"/ops": ops_app})

    with ExitStack() as stack:
        snapshot.start()
        stack.callback(snapshot.stop)
        for name in (
            "cryptocom_worker_pool",
            "cryptocom_research",
            "cryptocom_autobalancer",
            "cryptocom_vault",
        ):
            worker = ops_app.extensions[name]
            worker.start()
            stack.callback(worker.stop)
        start_scheduler()
        stack.callback(stop_scheduler)
        serve(
            application,
            host=os.getenv("HOST", "127.0.0.1"),
            port=int(os.getenv("PORT", "5000")),
            threads=settings.waitress_threads,
        )


if __name__ == "__main__":
    main()
