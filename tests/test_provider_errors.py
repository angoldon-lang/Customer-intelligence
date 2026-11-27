"""Tests for what the search log says when a provider call fails.

Il log delle ricerche esiste per dire cosa non ha funzionato: registrare
"request exception" per qualunque guasto non aiuta nessuno.
"""

import requests
import pytest

from app.providers.base import describe_request_error
from app.providers.apitube import APITubeProvider
from app.providers.gnews import GNewsProvider


def http_error(status_code):
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"{status_code} Server Error for url: https://x/y",
                              response=response)


# --- naming the cause -------------------------------------------------

@pytest.mark.parametrize("exc,expected", [
    (requests.ConnectionError("Failed to resolve 'api.apitube.io'"), "connessione fallita"),
    (requests.Timeout("Read timed out"), "timeout dopo 30s"),
    (requests.exceptions.SSLError("certificate verify failed"), "errore TLS"),
    (ValueError("Expecting value: line 1 column 1"), "risposta non in formato JSON"),
    (http_error(500), "HTTP 500"),
    (http_error(400), "HTTP 400"),
])
def test_each_kind_of_failure_is_named(exc, expected):
    assert describe_request_error(exc, timeout=30).startswith(expected)


def test_the_underlying_message_is_kept():
    """Senza il dettaglio, "connessione fallita" non dice se e' il DNS,
    la rete o il firewall."""
    exc = requests.ConnectionError("Failed to resolve 'api.apitube.io'")

    assert "api.apitube.io" in describe_request_error(exc)


def test_a_timeout_says_how_long_it_waited():
    assert "45s" in describe_request_error(requests.Timeout("timed out"), timeout=45)


def test_a_very_long_message_is_cut():
    exc = requests.ConnectionError("x" * 900)

    result = describe_request_error(exc)

    assert len(result) < 200
    assert result.endswith("…")


# --- not leaking the key ----------------------------------------------

def test_an_api_key_in_the_url_is_hidden():
    """Il testo finisce nel log scaricabile in CSV, e GNews manda la
    chiave come parametro nell'URL."""
    exc = requests.ConnectionError(
        "Max retries exceeded with url: /v4/search?q=Acme&apikey=SEGRETO123&max=10"
    )

    result = describe_request_error(exc)

    assert "SEGRETO123" not in result
    assert "apikey=***" in result


@pytest.mark.parametrize("parametro", ["api_key", "apikey", "token", "access_token", "key", "secret"])
def test_every_spelling_of_the_key_parameter_is_hidden(parametro):
    exc = requests.ConnectionError(f"url: /search?{parametro}=SEGRETO123&q=x")

    assert "SEGRETO123" not in describe_request_error(exc)


def test_hiding_the_key_keeps_the_rest_readable():
    exc = requests.ConnectionError(
        "HTTPSConnectionPool(host='gnews.io', port=443): url: /v4/search?apikey=ABC123"
    )

    result = describe_request_error(exc)

    assert "gnews.io" in result
    assert "ABC123" not in result


# --- what the providers record ----------------------------------------

def test_apitube_records_the_real_cause(monkeypatch):
    provider = APITubeProvider(api_key="chiave-di-prova")

    def explode(*args, **kwargs):
        raise requests.ConnectionError("Failed to resolve 'api.apitube.io'")

    monkeypatch.setattr(requests, "get", explode)
    provider.search_company_news("Acme S.p.A.")

    assert provider.last_call_error != "request exception"
    assert "connessione fallita" in provider.last_call_error
    assert "api.apitube.io" in provider.last_call_error


def test_gnews_records_the_real_cause_without_the_key(monkeypatch):
    provider = GNewsProvider(api_key="SEGRETO123")

    def explode(*args, **kwargs):
        raise requests.ConnectionError(
            "Max retries exceeded with url: /v4/search?apikey=SEGRETO123"
        )

    monkeypatch.setattr(requests, "get", explode)
    provider.search_company_news("Acme S.p.A.")

    assert "connessione fallita" in provider.last_call_error
    assert "SEGRETO123" not in provider.last_call_error
