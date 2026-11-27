"""Tests for collapsing the same story picked up from different sources.

La stessa notizia ripresa da due testate ha URL diversi e titoli
riscritti: ne' il confronto sugli URL ne' quello sui titoli esatti la
riconoscono, e finiva in elenco due volte.
"""

from datetime import datetime

import pytest

from app.models import Company, NewsItem
from app.providers.base import NewsArticle
from app.services.news_searcher import NewsSearcher


# --- riconoscere la stessa notizia ------------------------------------

STESSA_NOTIZIA = [
    ("Aquafil chiude il bilancio 2026 con ricavi in crescita",
     "Aquafil, bilancio 2026: ricavi in crescita del 12%"),
    ("CMC Ravenna si aggiudica l'appalto per la metro di Milano",
     "Metro di Milano, l'appalto va a CMC Ravenna"),
    ("Genesys Informatica acquisisce la torinese Datatech",
     "Genesys Informatica acquisisce Datatech"),
    ("Aquafil apre un nuovo stabilimento in Slovenia",
     "Nuovo stabilimento Aquafil in Slovenia"),
    ("Banca Sella lancia il nuovo piano industriale 2027-2030",
     "Il nuovo piano industriale 2027-2030 di Banca Sella"),
]

NOTIZIE_DIVERSE = [
    # Stessa azienda, fatti diversi.
    ("Aquafil chiude il bilancio 2026 con ricavi in crescita",
     "Aquafil apre un nuovo stabilimento in Slovenia"),
    ("CMC Ravenna si aggiudica l'appalto per la metro di Milano",
     "CMC Ravenna completa i lavori della metro di Roma"),
    ("Genesys Informatica acquisisce la torinese Datatech",
     "Genesys Informatica assume 50 persone a Torino"),
    ("Banca Sella lancia il nuovo piano industriale 2027-2030",
     "Banca Sella nomina il nuovo direttore generale"),
    # I casi insidiosi: quasi le stesse parole, significato opposto.
    ("Aquafil, utile in crescita nel primo trimestre",
     "Aquafil, utile in calo nel quarto trimestre"),
    ("2Night entra nel capitale di Foodie srl",
     "2Night cede la partecipazione in Foodie srl"),
]


@pytest.mark.parametrize("a,b", STESSA_NOTIZIA)
def test_the_same_story_retold_is_recognised(a, b):
    assert NewsSearcher.is_same_story(a, b)


@pytest.mark.parametrize("a,b", NOTIZIE_DIVERSE)
def test_different_stories_are_kept_apart(a, b):
    assert not NewsSearcher.is_same_story(a, b)


def test_the_comparison_ignores_accents_case_and_spacing():
    assert NewsSearcher.is_same_story(
        "Società Accentata apre a Milano",
        "SOCIETA   ACCENTATA  APRE  A MILANO",
    )


def test_a_title_too_short_is_never_merged():
    """Con due o tre parole non c'e' abbastanza per decidere: meglio una
    notizia doppia che una buttata via."""
    assert not NewsSearcher.is_same_story("Aquafil cresce", "Aquafil cala")


def test_a_title_is_the_same_story_as_itself():
    titolo = "Aquafil chiude il bilancio 2026 con ricavi in crescita"

    assert NewsSearcher.is_same_story(titolo, titolo)


def test_empty_titles_do_not_match():
    assert not NewsSearcher.is_same_story("", "")
    assert not NewsSearcher.is_same_story(None, "Aquafil apre in Slovenia oggi")


# --- nel giro di ricerca ----------------------------------------------

class FakeProvider:
    """Un provider che restituisce i titoli che gli diamo."""

    fallback_only = False

    def __init__(self, nome, titoli):
        self.nome = nome
        self.titoli = titoli
        self.last_call_error = None

    def search_company_news(self, company_name, keywords=None):
        return [
            NewsArticle(
                title=titolo,
                url=f"https://{self.nome}.it/{indice}",
                source_name=self.nome,
                source_type="news",
                published_date=datetime.utcnow(),
                summary="",
            )
            for indice, titolo in enumerate(self.titoli)
        ]


@pytest.fixture
def azienda():
    """search_company_news non tocca il database: basta l'oggetto."""
    return Company(company_name="Aquafil S.p.A.", status="Attiva")


def test_two_sources_with_the_same_story_yield_one_item(azienda):
    fonte_a = FakeProvider("primafonte", ["Aquafil chiude il bilancio 2026 con ricavi in crescita"])
    fonte_b = FakeProvider("secondafonte", ["Aquafil, bilancio 2026: ricavi in crescita del 12%"])

    items, summary = NewsSearcher().search_company_news(azienda, [fonte_a, fonte_b])

    assert len(items) == 1
    assert "duplicati scartati:1" in summary


def test_the_copy_kept_is_the_one_from_the_source_asked_first(azienda):
    """L'ordine delle fonti si imposta in Impostazioni: la deduplica deve
    rispettarlo, non annullarlo."""
    prioritaria = FakeProvider("prioritaria", ["Aquafil apre un nuovo stabilimento in Slovenia"])
    secondaria = FakeProvider("secondaria", ["Nuovo stabilimento Aquafil in Slovenia"])

    items, _ = NewsSearcher().search_company_news(azienda, [prioritaria, secondaria])

    assert items[0]["source_name"] == "prioritaria"


def test_different_stories_from_two_sources_are_both_kept(azienda):
    fonte_a = FakeProvider("a", ["Aquafil chiude il bilancio 2026 con ricavi in crescita"])
    fonte_b = FakeProvider("b", ["Aquafil apre un nuovo stabilimento in Slovenia"])

    items, summary = NewsSearcher().search_company_news(azienda, [fonte_a, fonte_b])

    assert len(items) == 2
    assert not any("duplicati" in voce for voce in summary)


def test_a_clean_run_says_nothing_about_duplicates(azienda):
    fonte = FakeProvider("a", ["Aquafil apre un nuovo stabilimento in Slovenia"])

    _, summary = NewsSearcher().search_company_news(azienda, [fonte])

    assert not any("duplicati" in voce for voce in summary)


def test_three_sources_with_the_same_story_leave_one(azienda):
    fonti = [
        FakeProvider("a", ["CMC Ravenna si aggiudica l'appalto per la metro di Milano"]),
        FakeProvider("b", ["Metro di Milano, l'appalto va a CMC Ravenna"]),
        FakeProvider("c", ["Appalto metro di Milano a CMC Ravenna"]),
    ]

    items, summary = NewsSearcher().search_company_news(azienda, fonti)

    assert len(items) == 1
    assert "duplicati scartati:2" in summary


# --- la ripresa che arriva giorni dopo --------------------------------

@pytest.fixture
def db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def searcher():
    from app.services.heuristic_classifier import HeuristicClassifier

    s = NewsSearcher()
    s.classifier = HeuristicClassifier()
    return s


def salva(db, titolo="Aquafil S.p.A."):
    azienda = Company(company_name=titolo, status="Attiva")
    db.add(azienda)
    db.commit()
    return azienda


def notizia(titolo, url, fonte="altra testata"):
    return {
        "title": titolo,
        "url": url,
        "source_name": fonte,
        "source_type": "news",
        "published_date": datetime.utcnow(),
        "summary": "",
        "company_name": "Aquafil S.p.A.",
    }


def test_a_retelling_found_in_a_later_run_is_not_saved_again(db, searcher):
    """L'originale e' in archivio da giorni; la ripresa ha un altro URL e
    un titolo riscritto, quindi passerebbe per notizia nuova."""
    azienda = salva(db)
    searcher.process_and_classify_news(db, azienda, [
        notizia("Aquafil chiude il bilancio 2026 con ricavi in crescita",
                "https://primofonte.it/1"),
    ])

    salvate = searcher.process_and_classify_news(db, azienda, [
        notizia("Aquafil, bilancio 2026: ricavi in crescita del 12%",
                "https://altrafonte.it/9"),
    ])

    assert salvate == []
    assert db.query(NewsItem).count() == 1
    assert searcher.last_duplicates_saved == 1


def test_a_genuinely_new_story_is_still_saved(db, searcher):
    azienda = salva(db)
    searcher.process_and_classify_news(db, azienda, [
        notizia("Aquafil chiude il bilancio 2026 con ricavi in crescita",
                "https://primofonte.it/1"),
    ])

    salvate = searcher.process_and_classify_news(db, azienda, [
        notizia("Aquafil apre un nuovo stabilimento in Slovenia",
                "https://primofonte.it/2"),
    ])

    assert len(salvate) == 1
    assert db.query(NewsItem).count() == 2


def test_the_same_story_about_another_company_is_not_touched(db, searcher):
    """Il confronto e' per azienda: due clienti possono comparire nella
    stessa notizia di settore."""
    prima = salva(db, "Aquafil S.p.A.")
    seconda = salva(db, "CMC Ravenna Soc. Coop.")
    testo = "Il distretto tessile chiude il 2026 con ricavi in forte crescita"

    searcher.process_and_classify_news(db, prima, [notizia(testo, "https://a.it/1")])
    salvate = searcher.process_and_classify_news(db, seconda, [notizia(testo, "https://a.it/2")])

    assert len(salvate) == 1
