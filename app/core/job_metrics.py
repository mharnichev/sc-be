"""Task-local worker telemetry. Labels must be fixed code values, never payload data."""
import asyncio
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from time import perf_counter
from types import SimpleNamespace

_current_metrics = ContextVar("job_metrics", default=None)
_current_job = ContextVar("current_job", default=None)
_current_sql = ContextVar("job_sql_counter", default=None)


def create_job_metrics(registry):
    from prometheus_client import Counter, Gauge, Histogram

    return SimpleNamespace(
        duration=Histogram(
            "soulcuts_job_duration_seconds", "Active iteration time excluding scheduler sleep",
            ("job", "outcome"), registry=registry,
            buckets=(.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
        ),
        queries=Counter("soulcuts_job_sql_statements", "Cursor executions including failed statements",
                        ("job",), registry=registry),
        success=Gauge("soulcuts_job_last_success_timestamp_seconds", "Last iteration without an escaping error",
                      ("job",), registry=registry, multiprocess_mode="mostrecent"),
        polls=Counter("soulcuts_job_polls", "Queue polls finding eligible work or empty",
                      ("job", "result"), registry=registry),
        items=Counter("soulcuts_job_items", "Work items by processing outcome or stage",
                      ("job", "outcome"), registry=registry),
        depth=Gauge("soulcuts_job_queue_ready", "Ready jobs at last queue sample", ("job",), registry=registry, multiprocess_mode="mostrecent"),
        age=Gauge("soulcuts_job_queue_oldest_age_seconds", "Age since creation of oldest ready job",
                  ("job",), registry=registry, multiprocess_mode="mostrecent"),
        sampled=Gauge("soulcuts_job_queue_sample_timestamp_seconds", "Last successful queue sample",
                      ("job",), registry=registry, multiprocess_mode="mostrecent"),
        provider=Histogram(
            "soulcuts_job_provider_duration_seconds", "Provider attempt time including network waits",
            ("job", "provider", "outcome"), registry=registry,
            buckets=(.01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120),
        ),
        stage=Histogram(
            "soulcuts_job_stage_duration_seconds", "Time spent in a worker iteration stage",
            ("job", "stage", "outcome"), registry=registry,
            buckets=(.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
        ),
    )


@contextmanager
def collect_jobs(metrics):
    token = _current_metrics.set(metrics)
    try:
        yield
    finally:
        _current_metrics.reset(token)


def current_job_name() -> str | None:
    return _current_job.get()


def job_metrics_enabled() -> bool:
    return _current_metrics.get() is not None and current_job_name() is not None


def count_job_query():
    counter = _current_sql.get()
    if counter is not None:
        with suppress(Exception):
            counter.inc()


def record_poll(has_work: bool):
    if job_metrics_enabled():
        with suppress(Exception):
            _current_metrics.get().polls.labels(current_job_name(), "busy" if has_work else "empty").inc()


def record_items(outcome: str, count: int = 1):
    if job_metrics_enabled() and count:
        with suppress(Exception):
            _current_metrics.get().items.labels(current_job_name(), outcome).inc(count)


def observe_queue(depth: int, oldest_age_seconds: float):
    if job_metrics_enabled():
        metrics, name = _current_metrics.get(), current_job_name()
        with suppress(Exception):
            metrics.depth.labels(name).set(depth)
            metrics.age.labels(name).set(max(0, oldest_age_seconds) if depth else 0)
            metrics.sampled.labels(name).set_to_current_time()


def provider_call(provider: str):
    return _job_timer("provider", provider)


def job_stage(stage: str):
    return _job_timer("stage", stage)


@contextmanager
def _job_timer(metric: str, label: str):
    if not job_metrics_enabled():
        yield
        return
    started = perf_counter()
    outcome = "error"
    try:
        yield
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    else:
        outcome = "ok"
    finally:
        with suppress(Exception):
            histogram = getattr(_current_metrics.get(), metric)
            histogram.labels(current_job_name(), label, outcome).observe(perf_counter() - started)


@contextmanager
def job_iteration(name: str):
    metrics = _current_metrics.get()
    if metrics is None:
        yield
        return
    counter = None
    with suppress(Exception):
        counter = metrics.queries.labels(name)
    job_token = _current_job.set(name)
    token = _current_sql.set(counter)
    started = perf_counter()
    outcome = "error"
    try:
        yield
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    else:
        outcome = "ok"
        with suppress(Exception):
            metrics.success.labels(name).set_to_current_time()
    finally:
        _current_sql.reset(token)
        _current_job.reset(job_token)
        with suppress(Exception):
            metrics.duration.labels(name, outcome).observe(perf_counter() - started)
