"""Test del riepilogo che arriva all'amministratore.

Questa email non racconta le notizie: dice cosa c'e' da fare. Vale solo
se arriva quando serve (e tace quando non serve) e se ogni voce porta
alla pagina dove l'azione si compie.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import (
    Base, Cluster, ClusterRecipient, Company, CompanyCluster, NewsItem, SearchLog,
)
from app.services import admin_digest


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def add_company(db, name="BATTISTELLA S.P.A.", **kwargs):
    campi = {"company_name": name, "status": "Attiva", "website": "https://b.it"}
    campi.update(kwargs)
    company = Company(**campi)
    db.add(company)
    db.commit()
    return company


def add_news(db, company, status="New", score=5, quando=None, titolo=None):
    news = NewsItem(
        company_id=company.id,
        title=titolo or f"Notizia {score} {status}",
        url=f"https://example.com/{company.id}-{status}-{score}-{titolo or ''}",
        source_name="Il Sole 24 Ore",
        status=status,
        relevance_score=score,
        published_date=datetime.utcnow(),
        created_at=quando or datetime.utcnow(),
    )
    db.add(news)
    db.commit()
    return news


# --- quando parte e quando tace ---------------------------------------

def test_nothing_new_means_no_email(db):
    """Un riepilogo che arriva anche a vuoto smette di essere letto."""
    company = add_company(db)
    add_news(db, company, quando=datetime.utcnow() - timedelta(days=3))

    dati = admin_digest.raccogli(db)

    assert dati["nuove"] == 0
    assert admin_digest.vale_la_pena(dati) is False


def test_one_new_item_is_enough(db):
    company = add_company(db)
    add_news(db, company)

    dati = admin_digest.raccogli(db)

    assert dati["nuove"] == 1
    assert admin_digest.vale_la_pena(dati) is True


def test_only_the_last_day_counts_as_new(db):
    company = add_company(db)
    add_news(db, company, titolo="vecchia", quando=datetime.utcnow() - timedelta(hours=30))
    add_news(db, company, titolo="fresca")

    assert admin_digest.raccogli(db)["nuove"] == 1


# --- cosa conta ------------------------------------------------------

def test_items_awaiting_a_decision_are_counted_whatever_their_age(db):
    """La coda da validare non e' solo l'ultimo giorno: se e' arretrata,
    il numero deve dirlo."""
    company = add_company(db)
    add_news(db, company, titolo="fresca")
    add_news(db, company, titolo="arretrata",
             quando=datetime.utcnow() - timedelta(days=10))

    dati = admin_digest.raccogli(db)

    assert dati["nuove"] == 1
    assert dati["da_validare"] == 2


def test_decided_items_are_not_in_the_queue(db):
    company = add_company(db)
    add_news(db, company, titolo="approvata", status="Approved")
    add_news(db, company, titolo="rifiutata", status="Rejected")
    add_news(db, company, titolo="da_vedere")

    assert admin_digest.raccogli(db)["da_validare"] == 1


def test_high_relevance_is_the_part_to_look_at_first(db):
    company = add_company(db)
    add_news(db, company, titolo="alta", score=9)
    add_news(db, company, titolo="soglia", score=7)
    add_news(db, company, titolo="bassa", score=3)

    assert admin_digest.raccogli(db)["alta_rilevanza"] == 2


def test_a_cluster_with_no_recipients_is_reported(db):
    """Genera un report che non parte, e non si nota da nessun'altra parte."""
    muto = Cluster(cluster_name="Top clienti", cluster_type="manual", active=True)
    servito = Cluster(cluster_name="Edilizia", cluster_type="sector", active=True)
    db.add_all([muto, servito])
    db.commit()
    db.add(ClusterRecipient(cluster_id=servito.id, email="chi@legge.it", active=True))
    db.commit()

    dati = admin_digest.raccogli(db)

    assert dati["cluster_senza_destinatari"] == ["Top clienti"]


def test_an_inactive_recipient_does_not_count_as_a_recipient(db):
    cluster = Cluster(cluster_name="Top clienti", cluster_type="manual", active=True)
    db.add(cluster)
    db.commit()
    db.add(ClusterRecipient(cluster_id=cluster.id, email="ex@collega.it", active=False))
    db.commit()

    assert admin_digest.raccogli(db)["cluster_senza_destinatari"] == ["Top clienti"]


def test_companies_that_cannot_be_searched_are_reported(db):
    """Senza sito ne' partita IVA la ricerca le salta: restano invisibili
    e nessuna pagina lo dice."""
    add_company(db, "CON SITO")
    add_company(db, "CON PIVA", website=None, tax_code="IT01234567890")
    add_company(db, "SENZA NIENTE", website=None, tax_code=None)
    add_company(db, "VUOTA", website="", tax_code="")
    add_company(db, "CHIUSA", status="Cessata", website=None, tax_code=None)

    assert admin_digest.raccogli(db)["aziende_da_arricchire"] == 2


def test_failing_sources_are_reported_with_their_message(db):
    company = add_company(db)
    for _ in range(3):
        db.add(SearchLog(company_id=company.id, status="error",
                         error_message="APITube: certificato non valido",
                         searched_at=datetime.utcnow()))
    db.add(SearchLog(company_id=company.id, status="error",
                     error_message="GDELT: tempo scaduto",
                     searched_at=datetime.utcnow()))
    db.add(SearchLog(company_id=company.id, status="found",
                     searched_at=datetime.utcnow()))
    db.commit()

    errori = admin_digest.raccogli(db)["errori"]

    assert errori[0] == ("APITube: certificato non valido", 3)
    assert ("GDELT: tempo scaduto", 1) in errori


def test_old_errors_are_not_reported(db):
    """Un problema di tre giorni fa, se e' passato, non e' un'azione."""
    company = add_company(db)
    db.add(SearchLog(company_id=company.id, status="error",
                     error_message="vecchio guasto",
                     searched_at=datetime.utcnow() - timedelta(days=3)))
    db.commit()

    assert admin_digest.raccogli(db)["errori"] == []


# --- il messaggio ----------------------------------------------------

def test_the_subject_says_what_needs_looking_at(db):
    company = add_company(db)
    for i in range(3):
        add_news(db, company, titolo=f"alta{i}", score=9)
    for i in range(6):
        add_news(db, company, titolo=f"media{i}", score=4)

    messaggio = admin_digest.componi(admin_digest.raccogli(db))

    assert "9 notizie nuove" in messaggio["subject"]
    assert "3 da guardare subito" in messaggio["subject"]


def test_the_subject_stays_plain_without_urgent_items(db):
    company = add_company(db)
    add_news(db, company, score=3)

    messaggio = admin_digest.componi(admin_digest.raccogli(db))

    assert messaggio["subject"] == "1 notizie nuove da validare"


def test_every_action_carries_a_link_to_where_it_is_done(db):
    company = add_company(db, "SENZA NIENTE", website=None, tax_code=None)
    add_news(db, company)
    cluster = Cluster(cluster_name="Top clienti", cluster_type="manual", active=True)
    db.add(cluster)
    db.commit()

    dati = admin_digest.raccogli(db, base_url="https://ci.interno:8001/")
    messaggio = admin_digest.componi(dati)

    assert "https://ci.interno:8001/triage" in messaggio["html"]
    assert "https://ci.interno:8001/clusters" in messaggio["html"]
    assert "https://ci.interno:8001/companies" in messaggio["html"]
    # La versione testo deve essere utile da sola: chi legge in un client
    # senza HTML deve avere gli stessi indirizzi.
    assert "https://ci.interno:8001/triage" in messaggio["text"]


def test_without_a_base_url_the_message_has_no_broken_links(db):
    """BASE_URL non configurato: meglio nessun pulsante che un link rotto."""
    company = add_company(db)
    add_news(db, company)

    messaggio = admin_digest.componi(admin_digest.raccogli(db))

    assert "href=\"\"" not in messaggio["html"]
    assert "/triage" not in messaggio["text"]
    assert "Valida le notizie" in messaggio["html"]


def test_nothing_pending_says_so_instead_of_an_empty_list(db):
    company = add_company(db)
    add_news(db, company, status="Approved")
    # Approvata: conta come nuova (e' arrivata oggi) ma non come coda.

    dati = admin_digest.raccogli(db)
    messaggio = admin_digest.componi(dati)

    assert dati["da_validare"] == 0
    assert "Niente in sospeso" in messaggio["html"]


def test_the_text_version_lists_the_same_actions(db):
    company = add_company(db)
    add_news(db, company, score=9)

    messaggio = admin_digest.componi(admin_digest.raccogli(db))

    assert "Valida le notizie" in messaggio["text"]
    assert "Notizie nuove: 1" in messaggio["text"]


def test_a_title_with_markup_cannot_break_the_email(db):
    """Titoli e messaggi d'errore arrivano da terzi: vanno protetti."""
    company = add_company(db, 'ACME <script>alert(1)</script>')
    add_news(db, company)
    db.add(SearchLog(company_id=company.id, status="error",
                     error_message='<img src=x onerror="alert(1)">',
                     searched_at=datetime.utcnow()))
    db.commit()

    html = admin_digest.componi(admin_digest.raccogli(db))["html"]

    # Quello che conta e' che non si aprano tag: il testo resta visibile,
    # ma con le parentesi angolari neutralizzate non e' piu' codice.
    assert "<script" not in html
    assert "<img" not in html
    assert "&lt;img src=x onerror=" in html


# --- invio -----------------------------------------------------------

def test_it_is_not_sent_without_an_administrator_address(db, monkeypatch):
    from app.config import settings

    company = add_company(db)
    add_news(db, company)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "")

    esito = admin_digest.invia_se_serve(db)

    assert esito["sent"] is False
    assert "amministratore" in esito["reason"]


def test_it_is_not_sent_when_there_is_nothing_new(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "admin@azienda.it")

    esito = admin_digest.invia_se_serve(db)

    assert esito["sent"] is False
    assert esito["reason"] == "nessuna notizia nuova"


def test_a_broken_mailbox_does_not_break_the_search_run(db, monkeypatch):
    """Lo scheduler chiama questa funzione in coda al giro: un problema
    di posta deve restare un esito, non un'eccezione."""
    from app.config import settings
    from app.services.email_sender import EmailSender

    company = add_company(db)
    add_news(db, company)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "admin@azienda.it")
    monkeypatch.setattr(EmailSender, "config_problem", lambda self: None)
    monkeypatch.setattr(EmailSender, "send_report",
                        lambda self, *a, **k: (_ for _ in ()).throw(OSError("SMTP giù")))

    esito = admin_digest.invia_se_serve(db)

    assert esito["sent"] is False
    assert "SMTP giù" in esito["reason"]


def test_it_goes_to_the_sender_address_configured_for_the_reports(db, monkeypatch):
    from app.config import settings
    from app.services.email_sender import EmailSender

    company = add_company(db)
    add_news(db, company)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "admin@azienda.it")
    monkeypatch.setattr(EmailSender, "config_problem", lambda self: None)

    inviati = []
    monkeypatch.setattr(
        EmailSender, "send_report",
        lambda self, dest, subject, html, text=None: inviati.append((dest, subject))
        or {"success": True},
    )

    esito = admin_digest.invia_se_serve(db)

    assert esito["sent"] is True
    assert inviati[0][0] == ["admin@azienda.it"]
