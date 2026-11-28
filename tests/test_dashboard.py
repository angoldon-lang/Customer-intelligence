"""Tests for the dashboard endpoint.

I numeri li conta il database: la pagina prima scaricava gli elenchi
interi di aziende, notizie, cluster e report per contarne le righe nel
browser.
"""

import itertools
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import AppSetting, Cluster, Company, NewsItem, MonitoringRun, SearchLog, SeenArticle
from app.services import auth

PASSWORD = "unaPasswordLunga1"


def wipe(db):
    for model in (NewsItem, SeenArticle, SearchLog, MonitoringRun, Cluster, Company, AppSetting):
        db.query(model).delete()
    db.commit()


@pytest.fixture
def db():
    session = SessionLocal()
    wipe(session)
    yield session
    wipe(session)
    session.close()


@pytest.fixture
def client(db):
    auth.login_throttle.record_success()
    c = TestClient(app, follow_redirects=False)
    c.post("/api/auth/setup", data={
        "username": "admin", "password": PASSWORD, "password_confirm": PASSWORD,
    })
    return c


def azienda(db, nome, stato="Attiva"):
    c = Company(company_name=nome, status=stato)
    db.add(c)
    db.commit()
    return c


_progressivo = itertools.count()


def notizia(db, company, giorni_fa=0, categoria="Finanza", stato="New"):
    # L'URL e' unico a database: serve un contatore, non id(object()),
    # che CPython riusa per oggetti di vita breve.
    n = NewsItem(
        company_id=company.id,
        title=f"Notizia su {company.company_name} del giorno -{giorni_fa}",
        url=f"https://x.it/{next(_progressivo)}",
        source_name="Testata", source_type="news",
        category=categoria, status=stato,
        created_at=datetime.utcnow() - timedelta(days=giorni_fa),
    )
    db.add(n)
    db.commit()
    return n


# --- i conteggi -------------------------------------------------------

def test_the_totals_come_from_the_database(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    azienda(db, "In pausa S.r.l.", stato="Pausa")
    db.add(Cluster(cluster_name="Clienti", active=True))
    db.commit()
    notizia(db, a)

    t = client.get("/api/dashboard").json()["totals"]

    assert t["companies"] == 2
    assert t["companies_monitored"] == 1
    assert t["companies_paused"] == 1
    assert t["clusters"] == 1
    assert t["news"] == 1


def test_pending_news_counts_what_waits_for_a_decision(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, stato="New")
    notizia(db, a, stato="Needs Review", categoria="Mercato")
    notizia(db, a, stato="Approved", categoria="Operations")

    assert client.get("/api/dashboard").json()["totals"]["news_pending"] == 2


# --- l'andamento ------------------------------------------------------

def test_the_series_has_one_point_per_day(client):
    data = client.get("/api/dashboard?days=7").json()

    assert len(data["per_day"]) == 7
    assert data["days"] == 7


def test_a_day_without_news_is_a_zero_not_a_hole(client, db):
    """Saltare i giorni vuoti farebbe sembrare continuo un andamento che
    non lo e'."""
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, giorni_fa=0)
    notizia(db, a, giorni_fa=3, categoria="Mercato")

    serie = client.get("/api/dashboard?days=7").json()["per_day"]

    assert [p["count"] for p in serie] == [0, 0, 0, 1, 0, 0, 1]
    assert serie[0]["date"] < serie[-1]["date"], "dal piu' vecchio al piu' recente"


def test_the_series_ends_today(client):
    serie = client.get("/api/dashboard?days=30").json()["per_day"]

    assert serie[-1]["date"] == str(datetime.utcnow().date())


def test_news_outside_the_window_are_left_out(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, giorni_fa=40)

    data = client.get("/api/dashboard?days=7").json()

    assert data["totals"]["news_in_range"] == 0
    assert data["totals"]["news"] == 1, "resta in archivio"


# --- raggruppamenti ---------------------------------------------------

def test_categories_are_ordered_by_size(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    for _ in range(3):
        notizia(db, a, categoria="Finanza")
    notizia(db, a, categoria="Mercato")

    categorie = client.get("/api/dashboard").json()["by_category"]

    assert [c["label"] for c in categorie] == ["Finanza", "Mercato"]
    assert categorie[0]["count"] == 3


def test_an_unclassified_news_item_is_named_not_blank(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, categoria=None)

    etichette = [c["label"] for c in client.get("/api/dashboard").json()["by_category"]]

    assert "Non classificata" in etichette
    assert None not in etichette


# --- copertura --------------------------------------------------------

def test_coverage_counts_companies_not_news(client, db):
    """Dieci notizie su una sola azienda non fanno il 100% di copertura."""
    a = azienda(db, "Aquafil S.p.A.")
    azienda(db, "Silenziosa S.r.l.")
    for i in range(10):
        notizia(db, a, giorni_fa=i % 3)

    c = client.get("/api/dashboard").json()["coverage"]

    assert c["monitored"] == 2
    assert c["with_news"] == 1
    assert c["without_news"] == 1


def test_a_paused_company_is_outside_the_coverage(client, db):
    azienda(db, "Attiva S.p.A.")
    azienda(db, "In pausa S.r.l.", stato="Pausa")

    assert client.get("/api/dashboard").json()["coverage"]["monitored"] == 1


# --- periodo ----------------------------------------------------------

@pytest.mark.parametrize("giorni", [7, 30, 90])
def test_the_allowed_ranges_work(client, giorni):
    assert client.get(f"/api/dashboard?days={giorni}").status_code == 200


def test_an_arbitrary_range_is_refused(client):
    """Senza limiti, days=100000 costruirebbe centomila punti."""
    assert client.get("/api/dashboard?days=100000").status_code == 400
    assert client.get("/api/dashboard?days=1").status_code == 400


def test_the_dashboard_needs_a_session(client):
    client.cookies.clear()

    assert client.get("/api/dashboard").status_code == 401


# --- aziende più citate ------------------------------------------------

def test_the_top_companies_are_ranked(client, db):
    molte = azienda(db, "Molto Citata S.p.A.")
    poche = azienda(db, "Poco Citata S.r.l.")
    for _ in range(4):
        notizia(db, molte)
    notizia(db, poche)

    top = client.get("/api/dashboard").json()["top_companies"]

    assert [t["name"] for t in top] == ["Molto Citata S.p.A.", "Poco Citata S.r.l."]
    assert top[0]["count"] == 4
    assert top[0]["id"] == molte.id, "serve per il link alle sue notizie"


def test_a_company_without_news_is_not_in_the_ranking(client, db):
    azienda(db, "Silenziosa S.r.l.")

    assert client.get("/api/dashboard").json()["top_companies"] == []
