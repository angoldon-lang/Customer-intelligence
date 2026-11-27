"""Tests for the downloadable import template, and for the CSV formats
Excel actually produces.
"""

import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.main import app
from app.database import SessionLocal
from app.models import AppSetting, Company
from app.services import auth
from app.services.importer import DataImporter
from app.services import import_template

PASSWORD = "unaPasswordLunga1"


def wipe(db):
    for model in (Company, AppSetting):
        db.query(model).delete()
    db.commit()


@pytest.fixture
def client():
    db = SessionLocal()
    wipe(db)
    db.close()
    auth.login_throttle.record_success()

    c = TestClient(app, follow_redirects=False)
    c.post("/api/auth/setup", data={
        "username": "admin", "password": PASSWORD, "password_confirm": PASSWORD,
    })
    yield c

    db = SessionLocal()
    wipe(db)
    db.close()


# --- downloading ------------------------------------------------------

def test_the_template_downloads_as_an_excel_file(client):
    response = client.get("/api/import/template")

    assert response.status_code == 200
    assert "spreadsheetml" in response.headers["content-type"]
    assert ".xlsx" in response.headers["content-disposition"]
    assert response.content[:2] == b"PK", "non e' un file xlsx"


def test_the_csv_variant_downloads_too(client):
    response = client.get("/api/import/template?format=csv")

    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert ".csv" in response.headers["content-disposition"]


def test_an_unknown_format_is_refused(client):
    assert client.get("/api/import/template?format=pdf").status_code == 400


def test_the_template_needs_a_session(client):
    client.cookies.clear()

    assert client.get("/api/import/template").status_code == 401


# --- what the file contains -------------------------------------------

def test_the_first_sheet_is_the_one_the_importer_reads(client):
    """pandas legge il primo foglio: le istruzioni non devono venire prima."""
    book = load_workbook(io.BytesIO(client.get("/api/import/template").content))

    assert book.sheetnames[0] == "Aziende"
    assert "Istruzioni" in book.sheetnames


def test_the_headers_are_exactly_the_columns_the_importer_looks_for():
    book = load_workbook(io.BytesIO(import_template.build_xlsx()))
    headers = [c.value for c in book["Aziende"][1]]

    expected = DataImporter.REQUIRED_COLUMNS + DataImporter.OPTIONAL_COLUMNS
    assert sorted(headers) == sorted(expected)
    assert headers[0] == "Ragione Sociale", "la colonna obbligatoria va per prima"


def test_the_sheet_to_fill_carries_no_example_companies():
    """Chi importa il template intatto non deve trovarsi dati finti dentro."""
    book = load_workbook(io.BytesIO(import_template.build_xlsx()))

    assert book["Aziende"].max_row == 1


def test_type_and_status_offer_only_values_the_app_understands():
    book = load_workbook(io.BytesIO(import_template.build_xlsx()))
    sheet = book["Aziende"]

    lists = {v.formula1 for v in sheet.data_validations.dataValidation}
    assert any("Attiva" in f and "Pausa" in f for f in lists), "manca la tendina Stato"
    assert any("Cliente" in f and "Prospect" in f for f in lists), "manca la tendina Tipo"


def test_the_instructions_warn_that_only_active_companies_are_searched():
    book = load_workbook(io.BytesIO(import_template.build_xlsx()))
    text = " ".join(
        str(cell.value) for row in book["Istruzioni"].iter_rows()
        for cell in row if cell.value
    )

    assert "Attiva" in text
    assert "Unknown" in text


# --- the round trip ---------------------------------------------------

def test_the_filled_template_imports(client):
    """La prova che conta: si scarica, si compila, si ricarica."""
    book = load_workbook(io.BytesIO(client.get("/api/import/template").content))
    sheet = book["Aziende"]
    sheet.append(["Società Accentata S.r.l.", "Cliente", "Attiva", "C-1",
                  "info@esempio.it", "Costruzioni", "IT00000000000",
                  "https://esempio.it", "Mario Rossi"])
    buffer = io.BytesIO()
    book.save(buffer)

    response = client.post(
        "/api/import",
        files={"file": ("compilato.xlsx", buffer.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )

    assert response.status_code == 200
    companies = response.json()["companies"]
    assert [c["company_name"] for c in companies] == ["Società Accentata S.r.l."]
    assert companies[0]["status"] == "Attiva", "sarebbe esclusa dalle ricerche"
    assert companies[0]["website"] == "https://esempio.it"


def test_the_untouched_template_imports_nothing_instead_of_failing(client):
    response = client.post(
        "/api/import",
        files={"file": ("vuoto.xlsx", import_template.build_xlsx(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )

    assert response.status_code == 200
    assert response.json()["companies"] == []


def test_the_csv_template_imports_once_filled(client):
    header = client.get("/api/import/template?format=csv").text
    filled = header + "Acme S.p.A.,Cliente,Attiva,,,,,,\r\n"

    response = client.post(
        "/api/import",
        files={"file": ("compilato.csv", filled.encode("utf-8"), "text/csv")},
    )

    assert response.status_code == 200
    assert [c["company_name"] for c in response.json()["companies"]] == ["Acme S.p.A."]


# --- the CSV shapes Excel writes --------------------------------------

@pytest.mark.parametrize("name,payload", [
    ("virgola", b"Ragione Sociale,Tipo,Stato\nAcme S.p.A.,Cliente,Attiva\n"),
    ("virgola con BOM",
     "﻿Ragione Sociale,Tipo,Stato\nAcme S.p.A.,Cliente,Attiva\n".encode()),
    # Excel in italiano salva i CSV col punto e virgola: prima venivano
    # letti come una sola colonna e l'import restituiva zero aziende
    # senza segnalare niente.
    ("punto e virgola", b"Ragione Sociale;Tipo;Stato\nAcme S.p.A.;Cliente;Attiva\n"),
    ("punto e virgola con BOM",
     "﻿Ragione Sociale;Tipo;Stato\nAcme S.p.A.;Cliente;Attiva\n".encode()),
    ("tabulazione", b"Ragione Sociale\tTipo\tStato\nAcme S.p.A.\tCliente\tAttiva\n"),
])
def test_the_csv_separator_is_recognised(name, payload):
    result = DataImporter().import_file(payload, "anagrafica.csv")

    assert len(result["companies"]) == 1, f"separatore non riconosciuto: {name}"
    assert result["companies"][0]["company_name"] == "Acme S.p.A."
    assert result["companies"][0]["status"] == "Attiva"


def test_a_single_column_file_still_works():
    """Un elenco di soli nomi non ha separatori: il riconoscimento
    automatico di pandas qui solleverebbe un errore."""
    result = DataImporter().import_file(b"Ragione Sociale\nABC Company\n", "a.csv")

    assert [c["company_name"] for c in result["companies"]] == ["ABC Company"]


def test_a_quoted_value_containing_the_separator_survives():
    payload = b'Ragione Sociale,Tipo\n"Rossi, Figli & C. Srl",Cliente\n'

    result = DataImporter().import_file(payload, "anagrafica.csv")

    assert result["companies"][0]["company_name"] == "Rossi, Figli & C. Srl"


def test_accented_names_survive_an_italian_excel_csv():
    payload = "﻿Ragione Sociale;Stato\nSocietà Accentata S.r.l.;Attiva\n".encode()

    result = DataImporter().import_file(payload, "anagrafica.csv")

    assert result["companies"][0]["company_name"] == "Società Accentata S.r.l."
