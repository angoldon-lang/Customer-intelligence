"""Test delle pagine: che esistano, che siano protette, e che la
separazione fra Impostazioni e Debug regga.

Impostazioni era diventata un elenco piatto di tredici riquadri in cui
configurazione e diagnostica stavano mescolate. Divise, il rischio e' che
un pezzo resti a meta': il markup di una pagina e il codice che lo
riempie nell'altra.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import AppSetting
from app.services import auth

PASSWORD = "unaPasswordLunga1"
TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


@pytest.fixture
def client():
    db = SessionLocal()
    db.query(AppSetting).delete()
    db.commit()
    db.close()

    auth.login_throttle.record_success()
    yield TestClient(app, follow_redirects=False)

    db = SessionLocal()
    db.query(AppSetting).delete()
    db.commit()
    db.close()
    auth.login_throttle.record_success()


@pytest.fixture
def logged_in(client):
    client.post("/api/auth/setup", data={
        "username": "admin", "password": PASSWORD, "password_confirm": PASSWORD,
    })
    return client


# --- la pagina Debug --------------------------------------------------

def test_the_debug_page_needs_a_login(client):
    client.post("/api/auth/setup", data={
        "username": "admin", "password": PASSWORD, "password_confirm": PASSWORD,
    })
    client.cookies.clear()

    response = client.get("/debug")

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_the_debug_page_carries_the_moved_sections(logged_in):
    html = logged_in.get("/debug").text

    assert "Log delle ricerche" in html
    assert "Storico monitoraggi" in html
    assert "Manutenzione" in html
    assert "Info sistema" in html


def test_the_settings_page_no_longer_carries_them(logged_in):
    html = logged_in.get("/settings").text

    assert "Log delle ricerche" not in html
    assert "Storico monitoraggi" not in html
    assert "Info sistema" not in html
    # ...ma dice dove sono finite.
    assert 'href="/debug"' in html


def test_the_settings_page_keeps_every_configuration_section(logged_in):
    html = logged_in.get("/settings").text

    for sezione in ["API Claude", "Accesso amministratore", "Configurazione Email (SMTP)",
                    "Personalizza il report", "Fonti notizie", "Scheduler monitoraggio",
                    "Filtri di default"]:
        assert sezione in html, sezione


def test_the_settings_sections_are_grouped_with_an_index(logged_in):
    """Il motivo della divisione: trovare una voce senza scorrere tutto."""
    html = logged_in.get("/settings").text

    gruppi = re.findall(r'class="settings-group" id="([a-z]+)"', html)

    assert gruppi == ["collegamenti", "ricerca", "report", "accesso"]
    for anc in gruppi:
        assert f'href="#{anc}"' in html


def test_both_pages_are_in_the_sidebar(logged_in):
    html = logged_in.get("/debug").text

    assert 'href="/settings"' in html
    assert 'href="/debug"' in html


# --- niente riferimenti orfani fra le due pagine ----------------------
#
# Il rischio della divisione: il JS cerca un elemento rimasto nell'altra
# pagina, e tutto quello che viene dopo quella riga non gira piu'.

def ids_usati(nome):
    testo = (TEMPLATES / nome).read_text(encoding="utf-8")
    return testo, set(re.findall(r"getElementById\('([^']+)'\)", testo))


@pytest.mark.parametrize("pagina", ["settings.html", "debug.html"])
def test_no_page_looks_for_an_element_it_does_not_have(pagina):
    testo, ids = ids_usati(pagina)

    mancanti = [i for i in ids if f'id="{i}"' not in testo]

    assert mancanti == [], f"{pagina} cerca elementi che non ha: {mancanti}"


def test_the_two_pages_do_not_share_element_ids(logged_in):
    """Se un id vive su entrambe, la divisione non e' finita."""
    _, su_settings = ids_usati("settings.html")
    _, su_debug = ids_usati("debug.html")

    assert su_settings & su_debug == set()


# --- icona del sito ---------------------------------------------------

def test_the_favicon_is_served(client):
    response = client.get("/static/favicon.svg")

    assert response.status_code == 200
    assert "svg" in response.headers["content-type"]


def test_every_page_declares_the_icon(logged_in):
    for percorso in ["/", "/settings", "/debug"]:
        html = logged_in.get(percorso).text
        assert 'rel="icon"' in html, percorso
        assert "favicon.svg" in html, percorso


def test_the_login_page_declares_the_icon_too(logged_in):
    """Ha un suo impianto (auth_base.html): si dimentica facilmente."""
    logged_in.cookies.clear()

    html = logged_in.get("/login").text

    assert 'rel="icon"' in html
    assert "favicon.svg" in html


# --- info di sistema --------------------------------------------------

def test_the_health_endpoint_feeds_the_debug_page(logged_in):
    """La pagina Debug mostra versione, SDK e modello: devono arrivare."""
    dati = logged_in.get("/api/health").json()

    for chiave in ["version", "anthropic_sdk", "anthropic_sdk_ok", "claude_model", "database"]:
        assert chiave in dati, chiave


# --- controllo di salute ----------------------------------------------

def test_healthz_answers_before_the_admin_exists(client):
    """Il controllo di salute di Docker parte prima che qualcuno abbia
    configurato la password: se risponde 303 verso /setup, il container
    resta "unhealthy" per sempre sull'installazione appena fatta."""
    response = client.get("/healthz")

    assert response.status_code == 200


def test_healthz_answers_without_a_session(logged_in):
    logged_in.cookies.clear()

    assert logged_in.get("/healthz").status_code == 200


def test_the_login_page_is_reachable_before_setup(client):
    """Era gia' cosi', ma dipende dallo stesso ramo del middleware."""
    response = client.get("/login")

    assert response.status_code in (200, 303)
