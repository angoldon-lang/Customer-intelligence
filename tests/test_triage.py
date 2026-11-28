"""Tests for the fast validation flow.

Con centinaia di notizie, quello che conta e' che una decisione non
richieda un giro di rete e che decisioni diverse viaggino insieme.
"""

import itertools

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import AppSetting, Cluster, Company, CompanyCluster, NewsItem, SeenArticle
from app.services import auth

PASSWORD = "unaPasswordLunga1"
_n = itertools.count()


def wipe(db):
    for model in (NewsItem, SeenArticle, CompanyCluster, Cluster, Company, AppSetting):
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


def azienda(db, nome):
    c = Company(company_name=nome, status="Attiva")
    db.add(c)
    db.commit()
    return c


def notizia(db, company, stato="New", rilevanza=5, titolo=None):
    n = NewsItem(
        company_id=company.id,
        title=titolo or f"Notizia {next(_n)} su {company.company_name}",
        url=f"https://x.it/{next(_n)}",
        source_name="Testata", source_type="news",
        status=stato, relevance_score=rilevanza,
        summary="Due righe di sintesi.", why_it_matters="Conta per questo motivo.",
    )
    db.add(n)
    db.commit()
    return n


# --- la coda ----------------------------------------------------------

def test_the_queue_holds_only_what_needs_deciding(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, stato="New")
    notizia(db, a, stato="Needs Review")
    notizia(db, a, stato="Approved")
    notizia(db, a, stato="Rejected")

    d = client.get("/api/triage").json()

    assert d["remaining"] == 2
    assert {i["status"] for i in d["items"]} == {"New", "Needs Review"}


def test_each_item_carries_everything_needed_to_decide(client, db):
    """Una chiamata per notizia, con centinaia di voci, e' il motivo per
    cui si aspetta."""
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a)

    item = client.get("/api/triage").json()["items"][0]

    for campo in ("title", "url", "source_name", "summary", "why_it_matters",
                  "relevance_score", "company_name", "company_pending"):
        assert campo in item, f"manca {campo}: costringerebbe a un'altra chiamata"
    assert item["company_name"] == "Aquafil S.p.A."


def test_the_most_relevant_come_first_within_a_company(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, rilevanza=3)
    notizia(db, a, rilevanza=9)
    notizia(db, a, rilevanza=6)

    punteggi = [i["relevance_score"] for i in client.get("/api/triage").json()["items"]]

    assert punteggi == sorted(punteggi, reverse=True)


def test_news_of_one_company_stay_together(client, db):
    """Saltare da un cliente all'altro costringe a ricostruire il
    contesto a ogni voce."""
    a = azienda(db, "Aquafil S.p.A.")
    b = azienda(db, "CMC Ravenna")
    for _ in range(2):
        notizia(db, a)
        notizia(db, b)

    nomi = [i["company_name"] for i in client.get("/api/triage").json()["items"]]

    assert nomi == sorted(nomi, key=nomi.index), "ordine stabile"
    assert len(set(nomi[:2])) == 1, "le prime due sono della stessa azienda"


def test_how_many_are_left_for_this_company_is_reported(client, db):
    """Serve al pulsante «tutte quelle di questa azienda»."""
    a = azienda(db, "Aquafil S.p.A.")
    for _ in range(4):
        notizia(db, a)

    assert client.get("/api/triage").json()["items"][0]["company_pending"] == 4


def test_the_queue_can_be_narrowed_to_what_matters(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a, rilevanza=3)
    notizia(db, a, rilevanza=8)

    d = client.get("/api/triage?min_relevance=7").json()

    assert d["remaining"] == 1
    assert d["items"][0]["relevance_score"] == 8


def test_the_queue_can_be_narrowed_to_a_cluster(client, db):
    dentro = azienda(db, "Nel cluster S.p.A.")
    fuori = azienda(db, "Fuori dal cluster S.r.l.")
    c = Cluster(cluster_name="Strategici", active=True)
    db.add(c)
    db.commit()
    db.add(CompanyCluster(company_id=dentro.id, cluster_id=c.id))
    db.commit()
    notizia(db, dentro)
    notizia(db, fuori)

    d = client.get(f"/api/triage?cluster_id={c.id}").json()

    assert [i["company_name"] for i in d["items"]] == ["Nel cluster S.p.A."]


def test_the_block_is_capped_but_the_total_is_honest(client, db):
    """La pagina deve poter dire «e ce ne sono altre oltre queste»."""
    a = azienda(db, "Aquafil S.p.A.")
    for _ in range(12):
        notizia(db, a)

    d = client.get("/api/triage?limit=5").json()

    assert d["returned"] == 5
    assert d["remaining"] == 12


def test_an_absurd_limit_is_capped(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    notizia(db, a)

    assert client.get("/api/triage?limit=100000").status_code == 200


# --- le decisioni -----------------------------------------------------

def test_mixed_decisions_travel_in_one_call(client, db):
    """E' il punto: alternando approva e rifiuta, un endpoint a stato
    singolo obbligherebbe a una chiamata per notizia."""
    a = azienda(db, "Aquafil S.p.A.")
    uno, due, tre = notizia(db, a), notizia(db, a), notizia(db, a)

    r = client.post("/api/triage/decisions", json={"decisions": [
        {"id": uno.id, "status": "Approved"},
        {"id": due.id, "status": "Rejected"},
        {"id": tre.id, "status": "Approved"},
    ]})

    assert r.status_code == 200
    assert r.json()["total"] == 3
    db.expire_all()
    assert [db.get(NewsItem, i.id).status for i in (uno, due, tre)] == [
        "Approved", "Rejected", "Approved",
    ]


def test_the_remaining_count_comes_back_with_the_decision(client, db):
    a = azienda(db, "Aquafil S.p.A.")
    uno = notizia(db, a)
    notizia(db, a)

    r = client.post("/api/triage/decisions",
                    json={"decisions": [{"id": uno.id, "status": "Approved"}]})

    assert r.json()["remaining"] == 1


@pytest.mark.parametrize("stato", ["Sent", "Duplicate", "New", "qualunque"])
def test_only_approve_and_reject_are_decisions(client, db, stato):
    """«New» non e' una decisione: e' lo stato di partenza."""
    a = azienda(db, "Aquafil S.p.A.")
    n = notizia(db, a)

    r = client.post("/api/triage/decisions",
                    json={"decisions": [{"id": n.id, "status": stato}]})

    assert r.status_code == 400


def test_an_empty_batch_is_refused(client):
    assert client.post("/api/triage/decisions", json={"decisions": []}).status_code == 400


def test_a_decision_without_an_id_is_refused(client, db):
    r = client.post("/api/triage/decisions",
                    json={"decisions": [{"status": "Approved"}]})

    assert r.status_code == 400


def test_an_oversized_batch_is_refused(client):
    r = client.post("/api/triage/decisions", json={
        "decisions": [{"id": i, "status": "Approved"} for i in range(501)]
    })

    assert r.status_code == 400


# --- tutta l'azienda in un colpo --------------------------------------

def test_a_whole_company_can_be_decided_at_once(client, db):
    """Venti notizie inutili dello stesso cliente non devono costare venti
    decisioni."""
    a = azienda(db, "Rumorosa S.p.A.")
    altra = azienda(db, "Da non toccare S.r.l.")
    for _ in range(5):
        notizia(db, a)
    intatta = notizia(db, altra)

    r = client.post(f"/api/triage/company/{a.id}", json={"status": "Rejected"})

    assert r.json()["updated"] == 5
    db.expire_all()
    assert db.get(NewsItem, intatta.id).status == "New", "l'altra azienda non si tocca"


def test_deciding_a_company_returns_the_ids_it_touched(client, db):
    """Servono alla pagina per togliere quelle voci dalla coda senza
    ricaricarla."""
    a = azienda(db, "Rumorosa S.p.A.")
    attese = {notizia(db, a).id for _ in range(3)}

    r = client.post(f"/api/triage/company/{a.id}", json={"status": "Rejected"})

    assert set(r.json()["ids"]) == attese


def test_deciding_a_company_respects_the_relevance_filter(client, db):
    """Con il filtro attivo, «tutte» significa tutte quelle che si stanno
    guardando, non anche quelle nascoste."""
    a = azienda(db, "Aquafil S.p.A.")
    bassa = notizia(db, a, rilevanza=2)
    notizia(db, a, rilevanza=8)

    client.post(f"/api/triage/company/{a.id}", json={"status": "Rejected", "min_relevance": 7})

    db.expire_all()
    assert db.get(NewsItem, bassa.id).status == "New"


def test_a_company_with_nothing_pending_is_not_an_error(client, db):
    a = azienda(db, "Silenziosa S.r.l.")

    r = client.post(f"/api/triage/company/{a.id}", json={"status": "Approved"})

    assert r.status_code == 200
    assert r.json()["updated"] == 0


def test_an_invalid_company_decision_is_refused(client, db):
    a = azienda(db, "Aquafil S.p.A.")

    assert client.post(f"/api/triage/company/{a.id}",
                       json={"status": "Sent"}).status_code == 400


# --- accesso ----------------------------------------------------------

def test_the_triage_needs_a_session(client):
    client.cookies.clear()

    assert client.get("/api/triage").status_code == 401
    assert client.post("/api/triage/decisions",
                       json={"decisions": [{"id": 1, "status": "Approved"}]}).status_code == 401


def test_the_pages_are_separate(client):
    """Flusso settimanale, validazione e copertura sono tre viste
    distinte: erano tutte sulla stessa pagina."""
    for percorso in ("/flow", "/triage", "/coverage"):
        assert client.get(percorso).status_code == 200
