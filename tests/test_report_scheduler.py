"""Tests for the per-cluster report delivery schedule."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Cluster, Report
from app.services.report_scheduler import (
    FREQUENCY_DAYS,
    DEFAULT_FREQUENCY_DAYS,
    cluster_is_due,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def make_cluster(db, frequency="weekly"):
    cluster = Cluster(cluster_name="Top clienti", cluster_type="manual",
                      frequency=frequency, active=True)
    db.add(cluster)
    db.commit()
    return cluster


def add_sent_report(db, cluster, sent_at):
    report = Report(
        cluster_id=cluster.id,
        subject="Report",
        period_start=sent_at - timedelta(days=7),
        period_end=sent_at,
        status="Sent",
        sent_at=sent_at,
    )
    db.add(report)
    db.commit()
    return report


def test_cluster_never_sent_is_due(db):
    cluster = make_cluster(db)

    assert cluster_is_due(db, cluster) is True


def test_cluster_sent_within_interval_is_not_due(db):
    cluster = make_cluster(db, frequency="weekly")
    now = datetime.utcnow()
    add_sent_report(db, cluster, now - timedelta(days=2))

    assert cluster_is_due(db, cluster, now) is False


def test_cluster_sent_before_interval_is_due_again(db):
    cluster = make_cluster(db, frequency="weekly")
    now = datetime.utcnow()
    add_sent_report(db, cluster, now - timedelta(days=8))

    assert cluster_is_due(db, cluster, now) is True


def test_daily_cluster_is_due_after_one_day(db):
    cluster = make_cluster(db, frequency="daily")
    now = datetime.utcnow()
    add_sent_report(db, cluster, now - timedelta(days=1, hours=1))

    assert cluster_is_due(db, cluster, now) is True


def test_monthly_cluster_is_not_due_after_a_week(db):
    cluster = make_cluster(db, frequency="monthly")
    now = datetime.utcnow()
    add_sent_report(db, cluster, now - timedelta(days=7))

    assert cluster_is_due(db, cluster, now) is False


def test_unknown_frequency_falls_back_to_the_default_interval(db):
    cluster = make_cluster(db, frequency="quando_capita")
    now = datetime.utcnow()
    add_sent_report(db, cluster, now - timedelta(days=DEFAULT_FREQUENCY_DAYS - 1))

    assert cluster_is_due(db, cluster, now) is False


def test_draft_reports_do_not_count_as_sent(db):
    """Only a report actually delivered resets the cluster's clock."""
    cluster = make_cluster(db, frequency="weekly")
    now = datetime.utcnow()
    db.add(Report(
        cluster_id=cluster.id,
        subject="Report",
        period_start=now - timedelta(days=7),
        period_end=now,
        status="Draft",
    ))
    db.commit()

    assert cluster_is_due(db, cluster, now) is True


def test_every_monitoring_tier_has_a_report_interval(db):
    from app.services.scheduler import FREQUENCY_HOURS

    assert set(FREQUENCY_DAYS) == set(FREQUENCY_HOURS)


# --- giorno di invio scelto -------------------------------------------
#
# "Settimanale" da solo vuol dire "sette giorni dall'ultimo invio": se il
# primo report parte un giovedi' sera, tutti i successivi arrivano di
# giovedi' sera. Con send_day il cluster parte nel giorno scelto, e una
# volta sola anche se lo scheduler gira piu' volte in quel giorno.


def lunedi(ora=9):
    """Un lunedi' certo (2026-01-05), all'ora data."""
    return datetime(2026, 1, 5, ora, 0)


def test_weekly_on_monday_is_due_on_monday(db):
    cluster = make_cluster(db, frequency="weekly")
    cluster.send_day = 0
    db.commit()

    assert cluster_is_due(db, cluster, lunedi()) is True


def test_weekly_on_monday_is_not_due_on_tuesday(db):
    cluster = make_cluster(db, frequency="weekly")
    cluster.send_day = 0
    db.commit()

    martedi = lunedi() + timedelta(days=1)
    assert cluster_is_due(db, cluster, martedi) is False


def test_weekly_on_monday_goes_out_once_that_day(db):
    """Lo scheduler gira ogni giorno, ma anche piu' volte dopo un riavvio."""
    cluster = make_cluster(db, frequency="weekly")
    cluster.send_day = 0
    db.commit()
    add_sent_report(db, cluster, lunedi(7))

    assert cluster_is_due(db, cluster, lunedi(18)) is False


def test_weekly_on_monday_is_due_again_the_next_monday(db):
    cluster = make_cluster(db, frequency="weekly")
    cluster.send_day = 0
    db.commit()
    add_sent_report(db, cluster, lunedi())

    assert cluster_is_due(db, cluster, lunedi() + timedelta(days=7)) is True


def test_weekly_without_a_day_keeps_the_interval_behaviour(db):
    """I cluster creati prima di send_day non devono cambiare ritmo."""
    cluster = make_cluster(db, frequency="weekly")
    assert cluster.send_day is None

    now = datetime(2026, 1, 8, 20, 0)  # un giovedi'
    add_sent_report(db, cluster, now - timedelta(days=7))

    assert cluster_is_due(db, cluster, now) is True


def test_a_daily_cluster_goes_out_once_per_day(db):
    cluster = make_cluster(db, frequency="daily")
    add_sent_report(db, cluster, lunedi(7))

    assert cluster_is_due(db, cluster, lunedi(19)) is False
    assert cluster_is_due(db, cluster, lunedi() + timedelta(days=1)) is True


def test_the_send_day_is_ignored_on_a_daily_cluster(db):
    """Un giorno fisso con frequenza giornaliera non ha senso: vince
    "ogni giorno", invece di bloccare l'invio sei giorni su sette."""
    cluster = make_cluster(db, frequency="daily")
    cluster.send_day = 0
    db.commit()

    martedi = lunedi() + timedelta(days=1)
    assert cluster_is_due(db, cluster, martedi) is True


def test_next_due_at_points_at_the_chosen_day(db):
    from app.services.report_scheduler import next_due_at

    cluster = make_cluster(db, frequency="weekly")
    cluster.send_day = 2  # mercoledi'
    db.commit()

    prossimo = next_due_at(cluster, lunedi(), now=lunedi())

    assert prossimo.weekday() == 2
    assert prossimo > lunedi()
