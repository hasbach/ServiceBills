import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app as appmod


def test_success_records_a_run(app, client):
    """A normal fire creates one ScheduledJobRun row and marks it successful."""
    with app.app_context():
        calls = []
        appmod._run_scheduled_job("unit_test_job", lambda: calls.append(1))

        assert calls == [1]
        run = appmod.ScheduledJobRun.query.filter_by(job_name="unit_test_job").one()
        assert run.status == "success"
        assert run.started_at is not None
        assert run.finished_at is not None
        assert run.error is None


def test_failure_is_recorded_not_raised(app, client):
    """The wrapper must never let a job's exception escape -- APScheduler would
    otherwise log a scary traceback and, worse, a caller relying on this for
    audit purposes needs the failure captured in the row, not just in logs."""
    with app.app_context():
        def boom():
            raise ValueError("simulated failure")

        appmod._run_scheduled_job("unit_test_failing_job", boom)

        run = appmod.ScheduledJobRun.query.filter_by(job_name="unit_test_failing_job").one()
        assert run.status == "failed"
        assert "simulated failure" in run.error
        assert run.finished_at is not None


def test_sqlite_has_no_advisory_lock_and_still_runs_once(app, client):
    """Tests run on SQLite (see conftest.py), which has no pg_try_advisory_lock.
    The wrapper must not even attempt the Postgres-only lock dance there, and
    must still run the job exactly once."""
    with app.app_context():
        assert appmod.db.engine.dialect.name == "sqlite"
        calls = []
        appmod._run_scheduled_job("unit_test_sqlite_job", lambda: calls.append(1))
        assert calls == [1]


def test_old_runs_are_pruned(app, client):
    from datetime import datetime, timedelta

    with app.app_context():
        old = appmod.ScheduledJobRun(
            job_name="ancient_job", status="success",
            started_at=datetime.utcnow() - timedelta(days=appmod.SCHEDULED_JOB_RUN_RETENTION_DAYS + 5),
            finished_at=datetime.utcnow() - timedelta(days=appmod.SCHEDULED_JOB_RUN_RETENTION_DAYS + 5),
        )
        appmod.db.session.add(old)
        appmod.db.session.commit()

        appmod._run_scheduled_job("unit_test_job_triggering_prune", lambda: None)

        assert appmod.ScheduledJobRun.query.filter_by(job_name="ancient_job").count() == 0


def _use_lock_engine(monkeypatch, engine):
    monkeypatch.setattr(appmod, "db", SimpleNamespace(
        engine=engine, session=appmod.db.session, text=appmod.db.text,
    ))


@pytest.mark.parametrize("fails", [False, True])
def test_postgres_lock_uses_dedicated_connection(app, client, monkeypatch, fails):
    with app.app_context():
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        conn = engine.connect.return_value.__enter__.return_value
        conn.execute.return_value.scalar.return_value = True
        _use_lock_engine(monkeypatch, engine)

        def job():
            assert conn.execute.call_count == 1
            engine.connect.return_value.__exit__.assert_not_called()
            appmod.db.session.commit()
            if fails:
                raise ValueError("job failed")

        appmod._run_scheduled_job("dedicated_connection_job", job)

        engine.connect.assert_called_once_with()
        statements = [str(call.args[0]) for call in conn.execute.call_args_list]
        assert statements == ["SELECT pg_try_advisory_lock(:key)",
                              "SELECT pg_advisory_unlock(:key)"]
        assert conn.execute.call_args_list[0].args[1] == conn.execute.call_args_list[1].args[1]
        assert conn.commit.call_count == 2
        engine.connect.return_value.__exit__.assert_called_once()
        run = appmod.ScheduledJobRun.query.filter_by(job_name="dedicated_connection_job").one()
        assert run.status == ("failed" if fails else "success")


def test_postgres_busy_lock_closes_connection_and_skips(app, client, monkeypatch):
    with app.app_context():
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        conn = engine.connect.return_value.__enter__.return_value
        conn.execute.return_value.scalar.return_value = False
        _use_lock_engine(monkeypatch, engine)
        job = MagicMock()

        appmod._run_scheduled_job("busy_job", job)

        job.assert_not_called()
        assert conn.execute.call_count == 1
        engine.connect.return_value.__exit__.assert_called_once()
        assert appmod.ScheduledJobRun.query.filter_by(job_name="busy_job").count() == 0


def test_postgres_unlock_failure_discards_connection(app, client, monkeypatch):
    with app.app_context():
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        conn = engine.connect.return_value.__enter__.return_value
        conn.execute.side_effect = [MagicMock(scalar=lambda: True), RuntimeError("unlock failed")]
        _use_lock_engine(monkeypatch, engine)

        with pytest.raises(RuntimeError, match="unlock failed"):
            appmod._run_scheduled_job("unlock_failure_job", lambda: None)

        conn.invalidate.assert_called_once_with()
        engine.connect.return_value.__exit__.assert_called_once()


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_POSTGRES_URL"), reason="requires TEST_POSTGRES_URL")
def test_postgres_unlock_returns_true_and_next_fire_acquires(app, client, monkeypatch):
    """Use a real Postgres lock connection with SQLite audit bookkeeping."""
    from sqlalchemy import create_engine, event

    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=2, max_overflow=0, pool_timeout=2)
    unlock_results = []

    @event.listens_for(engine, "after_cursor_execute")
    def record_unlock(conn, cursor, statement, parameters, context, executemany):
        if "pg_advisory_unlock(" in statement:
            unlock_results.append(cursor.fetchone()[0])

    try:
        with app.app_context():
            _use_lock_engine(monkeypatch, engine)
            calls = []
            appmod._run_scheduled_job("integration_lock_job", lambda: calls.append(1))
            # Reserve the first backend so a reentrant acquisition cannot mask a leak.
            with engine.connect():
                appmod._run_scheduled_job("integration_lock_job", lambda: calls.append(1))
            assert calls == [1, 1]
            assert unlock_results == [True, True]
    finally:
        engine.dispose()
