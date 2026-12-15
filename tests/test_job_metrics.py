import asyncio
import ast
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from prometheus_client import CollectorRegistry

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from app.core.job_metrics import (
    collect_jobs, count_job_query, create_job_metrics, job_iteration, job_metrics_enabled, job_stage,
    observe_queue, provider_call, record_items, record_poll,
)
from app.core.metrics import ApiMetrics


def test_all_registered_jobs_measure_active_time():
    root = Path(__file__).parents[1] / "app"
    registered = {
        node.args[0].elts[1].id: node.args[0].elts[0].value
        for node in ast.walk(ast.parse((root / "main.py").read_text()))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "schedulers.append"
    }
    measured = {}
    for path in (root / "services").glob("*.py"):
        source = path.read_text()
        if "job_iteration(" not in source:
            continue
        for fn in ast.parse(source).body:
            if isinstance(fn, ast.AsyncFunctionDef) and fn.name in registered:
                block, = [n for n in ast.walk(fn) if isinstance(n, ast.With)
                          and ast.unparse(n.items[0].context_expr).startswith("job_iteration(")]
                measured[fn.name] = block.items[0].context_expr.args[0].value
                assert "asyncio.sleep(" not in ast.unparse(block)
    assert measured == registered and registered


def test_job_metrics_are_task_local_and_propagate_errors():
    registry = CollectorRegistry()

    async def run(name, error):
        with job_iteration(name):
            count_job_query()
            await asyncio.sleep(0)
            if error:
                raise error
            count_job_query()

    async def scenario():
        with collect_jobs(create_job_metrics(registry)):
            tasks = [asyncio.create_task(run(name, error)) for name, error in (
                ("ok", None), ("error", ValueError()), ("cancelled", asyncio.CancelledError()))]
            count_job_query()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert isinstance(results[1], ValueError)
            assert isinstance(results[2], asyncio.CancelledError)
        await run("disabled", None)

    asyncio.run(scenario())
    for name in ("ok", "error", "cancelled"):
        assert registry.get_sample_value("soulcuts_job_duration_seconds_count",
                                         {"job": name, "outcome": name}) == 1
        assert registry.get_sample_value("soulcuts_job_sql_statements_total",
                                         {"job": name}) == (2 if name == "ok" else 1)
        last = registry.get_sample_value("soulcuts_job_last_success_timestamp_seconds", {"job": name})
        assert (last is not None) == (name == "ok")
    assert registry.get_sample_value("soulcuts_job_sql_statements_total", {"job": "disabled"}) is None


def test_queue_metrics_only_record_active_workers():
    registry = CollectorRegistry()
    sample = registry.get_sample_value
    job = {"job": "worker"}
    with collect_jobs(create_job_metrics(registry)):
        assert not job_metrics_enabled()
        with job_iteration("worker"):
            assert job_metrics_enabled()
            record_poll(False)
            record_poll(True)
            record_items("retry", 2)
            observe_queue(3, 42)
            assert sample("soulcuts_job_queue_ready", job) == 3
            assert sample("soulcuts_job_queue_oldest_age_seconds", job) == 42
            observe_queue(0, 42)
            with provider_call("smtp"):
                pass
            for error in (ValueError, asyncio.CancelledError):
                with pytest.raises(error), provider_call("smtp"):
                    raise error()
        record_items("retry")
    with job_iteration("worker"):
        assert not job_metrics_enabled()
        observe_queue(4, 10)
    assert sample("soulcuts_job_queue_ready", job) == 0
    assert sample("soulcuts_job_queue_oldest_age_seconds", job) == 0
    assert sample("soulcuts_job_queue_sample_timestamp_seconds", job) > 0
    assert sample("soulcuts_job_items_total", dict(job, outcome="retry")) == 2
    for result in ("empty", "busy"):
        assert sample("soulcuts_job_polls_total", dict(job, result=result)) == 1
    for outcome in ("ok", "error", "cancelled"):
        assert sample("soulcuts_job_provider_duration_seconds_count",
                      dict(job, provider="smtp", outcome=outcome)) == 1


def test_job_stage_records_outcomes_only_during_a_job():
    registry = CollectorRegistry()
    with collect_jobs(create_job_metrics(registry)):
        with job_stage("fetch"):
            pass
        with job_iteration("worker"):
            with job_stage("fetch"):
                pass
            for error in (ValueError, asyncio.CancelledError):
                with pytest.raises(error), job_stage("fetch"):
                    raise error()
    counts = [sample.labels for metric in registry.collect() for sample in metric.samples
              if sample.name == "soulcuts_job_stage_duration_seconds_count" and sample.value == 1]
    assert sorted(counts, key=lambda labels: labels["outcome"]) == [
        {"job": "worker", "stage": "fetch", "outcome": outcome} for outcome in ("cancelled", "error", "ok")
    ]


def test_pool_attributes_return_to_original_worker_once():
    engine = create_engine("sqlite://", poolclass=QueuePool)
    metrics = ApiMetrics(None, port=0, engines={})
    sample = metrics.registry.get_sample_value
    labels = {"pool": "main", "job": "worker"}
    busy = "soulcuts_db_connections_checked_out_by_job"
    count = "soulcuts_db_connection_hold_seconds_count"
    with ExitStack() as stack:
        stack.callback(engine.dispose)
        stack.enter_context(collect_jobs(metrics.jobs))
        with ExitStack() as listeners:
            metrics._listen(listeners, "main", SimpleNamespace(sync_engine=engine))
            for index, action in enumerate(("close", "invalidate", "detach"), 1):
                with job_iteration("worker"):
                    conn = stack.enter_context(engine.connect())
                assert sample(busy, labels) == 1
                getattr(conn, action)()
                assert sample(busy, labels) == 0
                assert sample(count, labels) == index
            with job_iteration("worker"):
                stack.enter_context(engine.connect())
                assert sample(busy, labels) == 1
        assert sample(busy, labels) == 0
        assert sample(count, labels) == 3
