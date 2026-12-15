"""Regression for #124222: ``repeat`` when a schedule update turns a recurring job one-shot."""

from datetime import UTC, datetime, timedelta

import pytest

from cron.jobs import create_job, get_due_jobs, get_job, mark_job_run, update_job
from tools.cronjob_tools import cronjob


def test_recurring_job_that_ran_turned_oneshot_still_fires(hermes_home, fake_clock):
    """The recurring runs must not spend the one-shot's budget.

    ``completed`` counted the recurring runs; kept, the due scan retired the one-shot at its
    new time without firing it, while the update reported success.
    """
    hermes_home.set_timezone("UTC")
    now = fake_clock.freeze(datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC))
    job = create_job(prompt="digest", schedule="every 1h")
    mark_job_run(job["id"], success=True)
    mark_job_run(job["id"], success=True)

    updated = update_job(job["id"], {"schedule": "in 5m"})
    assert updated["repeat"] == {"times": 1, "completed": 0}

    fake_clock.freeze(now + timedelta(minutes=5, seconds=10))
    assert [j["id"] for j in get_due_jobs()] == [job["id"]]


def test_oneshot_flip_with_explicit_repeat_still_fires(hermes_home, fake_clock):
    """``repeat=1`` sent with the flip (the ``cronjob`` tool path) is a fresh budget too."""
    hermes_home.set_timezone("UTC")
    now = fake_clock.freeze(datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC))
    job = create_job(prompt="digest", schedule="every 1h")
    mark_job_run(job["id"], success=True)
    mark_job_run(job["id"], success=True)

    cronjob(action="update", job_id=job["id"], schedule="in 5m", repeat=1)
    assert get_job(job["id"])["repeat"] == {"times": 1, "completed": 0}

    fake_clock.freeze(now + timedelta(minutes=5, seconds=10))
    assert [j["id"] for j in get_due_jobs()] == [job["id"]]


def test_bounded_recurring_turned_oneshot_gets_one_run(hermes_home):
    """A bounded recurring budget does not carry over: the one-shot fires once, not up to N times."""
    job = create_job(prompt="poll", schedule="every 15m", repeat=5)
    mark_job_run(job["id"], success=True)

    updated = update_job(job["id"], {"schedule": "in 15m"})
    assert updated["repeat"] == {"times": 1, "completed": 0}


def test_exhausted_bounded_job_turned_oneshot_stays_terminal(hermes_home):
    """The reset does not reactivate a job that already used its whole budget."""
    job = create_job(prompt="poll", schedule="every 15m", repeat=2)
    mark_job_run(job["id"], success=True)
    mark_job_run(job["id"], success=True)
    before = get_job(job["id"])

    with pytest.raises(ValueError, match="Cannot activate terminal cron job"):
        update_job(job["id"], {"schedule": "in 15m"})
    assert get_job(job["id"])["repeat"] == before["repeat"]
