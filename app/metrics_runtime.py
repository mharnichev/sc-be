"""One loopback listener per API container, with process-local metric writers."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

JOBS = Path("/run/soulcuts-job-metrics")


class WorkerCollector:
    def __init__(self, directory: Path):
        self.directory = directory

    def collect(self):
        from prometheus_client.multiprocess import MultiProcessCollector, mark_process_dead

        for gauge in self.directory.glob("gauge_livesum_*.db"):
            pid = int(gauge.stem.rsplit("_", 1)[1])
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                mark_process_dead(pid, path=str(self.directory))
        files = list(self.directory.glob("*.db"))
        # During scheduler replacement a file can disappear between glob and read.
        try:
            return MultiProcessCollector.merge(files + list(JOBS.glob("*.db")))
        except FileNotFoundError:
            return MultiProcessCollector.merge(files + list(JOBS.glob("*.db")))


def run():
    # Set this before any worker imports prometheus_client. Each API generation
    # has its own directory, including during an overlapping rollout.
    with TemporaryDirectory(prefix="api-metrics-") as directory:
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = directory
        import uvicorn
        from prometheus_client import CollectorRegistry, start_http_server

        registry = CollectorRegistry()
        registry.register(WorkerCollector(Path(directory)))
        server, _ = start_http_server(int(os.environ["API_METRICS_PORT"]),
                                      addr="127.0.0.1", registry=registry)
        try:
            uvicorn.run("app.main:app", host="0.0.0.0", port=8000,
                        workers=int(os.environ["API_WORKERS"]), proxy_headers=True,
                        forwarded_allow_ips=os.environ["TRUSTED_PROXY_IPS"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    run()
