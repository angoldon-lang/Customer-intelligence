"""Tests for what the report email actually contains.

Two problems from the delivered email: the only link was the small source
name, and it pointed at a Google News /rss/ URL that opens raw XML
("Questo feed non e' disponibile") instead of the article.
"""

import re
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Company, Cluster, CompanyCluster, NewsItem
from app.services.reporter import ReportGenerator

# The opaque id format: the payload holds no publisher URL at all.
BROKEN_URL = "https://news.google.com/rss/articles/CBMisgFBVV95cUxOeWhQYQ"
TITLE = "Scienze motorie, sport e salute: nuovo bando di ammissione - unipr.it"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def cluster(db):
    company = Company(company_name="CISIA", status="Attiva", website="https://cisiaonline.it")
    db.add(company)
    cluster = Cluster(cluster_name="Account: Andrea Goldoni", cluster_type="manual",
                      frequency="weekly", active=True, min_relevance_score=5)
    db.add(cluster)
    db.commit()
    db.add(CompanyCluster(company_id=company.id, cluster_id=cluster.id))
    db.commit()
    return cluster


def add_news(db, cluster, **kwargs):
    company = db.query(Company).first()
    defaults = dict(
        company_id=company.id, title=TITLE, url=BROKEN_URL, source_name="unipr.it",
        status="Approved", relevance_score=6, urgency_score=4,
        commercial_score=5, risk_score=3, published_date=datetime.utcnow(),
    )
    defaults.update(kwargs)
    item = NewsItem(**defaults)
    db.add(item)
    db.commit()
    return item


def build(db, cluster):
    now = datetime.utcnow()
    return ReportGenerator().generate_cluster_report(
        db, cluster, now - timedelta(days=7), now + timedelta(days=1)
    )


# --- the link works ---------------------------------------------------

def test_a_broken_google_news_link_is_never_sent(db, cluster):
    add_news(db, cluster)

    report = build(db, cluster)

    assert "news.google.com/rss/articles" not in report.body_html
    assert "news.google.com/rss/articles" not in report.body_text


def test_the_reader_gets_a_search_on_the_headline_instead(db, cluster):
    add_news(db, cluster)

    report = build(db, cluster)

    assert "google.com/search" in report.body_html
    assert "Scienze+motorie" in report.body_html


def test_a_working_publisher_link_is_left_alone(db, cluster):
    add_news(db, cluster, url="https://www.unipr.it/notizie/bando-2026")

    report = build(db, cluster)

    assert "https://www.unipr.it/notizie/bando-2026" in report.body_html


def test_there_is_an_explicit_read_button_not_just_the_source_name(db, cluster):
    add_news(db, cluster)

    report = build(db, cluster)

    assert "Leggi l'articolo" in report.body_html
    assert "Leggi l'articolo" in report.body_text


def test_the_headline_itself_is_a_link(db, cluster):
    add_news(db, cluster)

    # Il titolo e' cliccabile, non solo il pulsante sotto. Conta che
    # dentro l'intestazione ci sia il link, non come e' stilata.
    assert re.search(r"<h3[^>]*>\s*<a href=", build(db, cluster).body_html)


# --- the text under the headline --------------------------------------

def test_the_summary_appears_in_the_email(db, cluster):
    add_news(db, cluster, summary="L'ateneo riapre le iscrizioni per i posti rimasti liberi.")

    report = build(db, cluster)

    assert "L'ateneo riapre le iscrizioni" in report.body_html
    assert "L'ateneo riapre le iscrizioni" in report.body_text


def test_why_it_matters_is_included(db, cluster):
    """The classifier writes this on every article and it used to be lost."""
    add_news(db, cluster, summary="Nuovo bando.",
             why_it_matters="CISIA gestisce i test di ammissione: possibile picco di traffico.")

    report = build(db, cluster)

    assert "possibile picco di traffico" in report.body_html


def test_the_text_is_capped_to_a_few_lines(db, cluster):
    add_news(db, cluster, summary="parola " * 200)

    text = ReportGenerator.article_text(db.query(NewsItem).first())

    assert len(text) <= 325
    assert text.endswith("...")


def test_the_placeholder_of_an_unclassified_item_is_not_shown(db, cluster):
    add_news(db, cluster, summary=None,
             why_it_matters="Classificazione AI fallita: credit balance too low")

    assert ReportGenerator.article_text(db.query(NewsItem).first()) == ""


def test_an_item_with_no_text_still_renders(db, cluster):
    add_news(db, cluster, summary=None, why_it_matters=None)

    report = build(db, cluster)

    assert TITLE in report.body_html
    assert "Leggi l'articolo" in report.body_html


def test_summary_and_why_are_not_duplicated(db, cluster):
    add_news(db, cluster, summary="Stessa frase.", why_it_matters="Stessa frase.")

    assert ReportGenerator.article_text(db.query(NewsItem).first()) == "Stessa frase."


# --- safety -----------------------------------------------------------

def test_markup_in_a_headline_cannot_break_the_email(db, cluster):
    """Headlines come from third-party feeds and went in unescaped."""
    add_news(db, cluster, title='Titolo <script>alert(1)</script> & "virgolette"')

    html = build(db, cluster).body_html

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


# --- le statistiche in testa al report --------------------------------
#
# Si calcolano dalle notizie che il report porta, non con query a parte:
# cosi' i numeri in alto non possono raccontare un periodo diverso
# dall'elenco sotto.


def stats(items):
    return ReportGenerator.report_stats(items)


def test_the_stats_count_what_the_report_carries(db, cluster):
    company = db.query(Company).first()
    altra = Company(company_name="ALMA MATER", status="Attiva", website="https://unibo.it")
    db.add(altra)
    db.commit()

    items = [
        add_news(db, cluster, title="a", url="https://e.it/1", relevance_score=9,
                 category="Finanziamenti", source_name="Il Sole"),
        add_news(db, cluster, title="b", url="https://e.it/2", relevance_score=8,
                 category="Finanziamenti", source_name="Il Sole"),
        add_news(db, cluster, title="c", url="https://e.it/3", relevance_score=4,
                 category="Nomine", source_name="Ansa", company_id=altra.id),
    ]
    for i in items:
        db.refresh(i)

    s = stats(items)

    assert s["totale"] == 3
    assert s["aziende"] == 2
    assert s["fonti"] == 2
    assert s["alta_rilevanza"] == 2          # >= 8
    assert s["media"] == 7.0                 # (9 + 8 + 4) / 3
    assert s["categorie"][0] == ("Finanziamenti", 2)
    assert dict(s["top_aziende"])[company.company_name] == 2


def test_news_without_a_category_is_not_lost_from_the_breakdown(db, cluster):
    item = add_news(db, cluster, category=None)
    db.refresh(item)

    assert stats([item])["categorie"] == [("Non classificata", 1)]


def test_the_average_survives_items_with_no_score(db, cluster):
    """Una notizia salvata senza classificazione AI non deve azzerare la media."""
    a = add_news(db, cluster, title="a", url="https://e.it/a", relevance_score=8)
    b = add_news(db, cluster, title="b", url="https://e.it/b", relevance_score=None)
    db.refresh(a)
    db.refresh(b)

    s = stats([a, b])

    assert s["totale"] == 2
    assert s["media"] == 8


def test_an_empty_report_has_no_division_by_zero(db, cluster):
    s = stats([])

    assert s == {"totale": 0, "aziende": 0, "fonti": 0, "alta_rilevanza": 0,
                 "media": 0, "categorie": [], "top_aziende": []}


def test_the_stat_tiles_appear_in_the_email(db, cluster):
    add_news(db, cluster)

    html = build(db, cluster).body_html

    assert "Notizie" in html
    assert "Aziende" in html
    assert "Di cosa si parla" in html


def test_hiding_the_scores_removes_the_relevance_tiles(db, cluster):
    """Chi nasconde i punteggi non deve ritrovarseli nelle statistiche."""
    from app.services import settings_store

    add_news(db, cluster)
    settings_store.save_settings(db, {"REPORT_SHOW_SCORES": "false"})

    html = build(db, cluster).body_html

    assert "Rilevanza" not in html
    assert "Temi" in html
    assert "Fonti" in html


def test_the_same_sentence_is_not_printed_twice(db, cluster):
    """summary e why_it_matters a volte coincidono: il report non deve
    ripetere la stessa frase due volte di fila."""
    frase = "Il bando riapre le iscrizioni per i posti rimasti liberi."
    add_news(db, cluster, summary=frase, why_it_matters=frase)

    html = build(db, cluster).body_html

    assert html.count(frase) == 1


def test_why_it_matters_still_shows_when_it_says_something_else(db, cluster):
    """La protezione contro la ripetizione non deve mangiare la frase che
    rende il report utile."""
    add_news(db, cluster,
             summary="Il bando riapre le iscrizioni.",
             why_it_matters="È il nostro primo cliente per fatturato sul segmento.")

    html = build(db, cluster).body_html

    assert "Perché conta" in html
    assert "primo cliente per fatturato" in html


def test_a_truncated_summary_still_counts_as_the_same_sentence(db, cluster):
    """Il corpo si taglia a 320 caratteri: il taglio non deve far passare
    per diversa una frase identica."""
    lunga = ("Il consorzio ha approvato il piano industriale che prevede "
             "l'ampliamento dello stabilimento e nuove assunzioni " * 4).strip()
    add_news(db, cluster, summary=lunga, why_it_matters=lunga)

    html = build(db, cluster).body_html

    assert "Perché conta" not in html
