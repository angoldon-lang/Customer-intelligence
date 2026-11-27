"""Template di esempio per l'import dell'anagrafica aziende.

Genera il file che si scarica da "Importa anagrafica aziende", con le
colonne che l'importatore legge davvero (vedi DataImporter.REQUIRED_COLUMNS
e OPTIONAL_COLUMNS) e i valori che il resto dell'applicazione si aspetta.
"""

import csv
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

# L'ordine e' quello in cui le colonne compaiono nel file. "Ragione
# Sociale" per prima perche' e' la sola obbligatoria.
COLUMNS = [
    ("Ragione Sociale", "Nome dell'azienda, come vuoi vederlo nei report", True),
    ("Tipo", "Cliente, Prospect, Fornitore, Partner", False),
    ("Stato", "Attiva, Pausa, Needs Review, Archiviata", False),
    ("Codice Cliente", "Codice interno, se lo usi", False),
    ("E-Mail", "Email aziendale", False),
    ("Codice Ateco", "Settore di attività", False),
    ("Codice Fiscale", "Partita IVA o codice fiscale", False),
    ("Sito Web", "Indirizzo del sito ufficiale", False),
    ("Referente Commerciale", "Chi segue il cliente", False),
]

# Solo "Attiva" entra nella ricerca: vedi COMPANY_STATUSES in main.py e il
# filtro status="Attiva" in news_searcher.
STATUSES = ["Attiva", "Pausa", "Needs Review", "Archiviata"]
TYPES = ["Cliente", "Prospect", "Fornitore", "Partner"]

EXAMPLES = [
    ["Aquafil S.p.A.", "Cliente", "Attiva", "C-00123", "info@aquafil.com",
     "Fabbricazione di fibre sintetiche", "IT00176480223", "https://aquafil.com",
     "Mario Rossi"],
    ["CMC Ravenna Soc. Coop.", "Cliente", "Attiva", "C-00124", "",
     "Costruzioni di edifici", "", "https://cmcgruppo.com", "Mario Rossi"],
    ["Genesys Informatica S.r.l.", "Prospect", "Pausa", "", "",
     "Consulenza informatica", "", "", "Anna Bianchi"],
]

HEADER_FILL = PatternFill("solid", fgColor="4F46E5")
HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
TITLE_FONT = Font(bold=True, size=13)
WIDTHS = [34, 14, 16, 16, 26, 34, 20, 30, 24]

FILENAME_XLSX = "template-anagrafica-aziende.xlsx"
FILENAME_CSV = "template-anagrafica-aziende.csv"


def _header_row(sheet, labels, widths):
    sheet.append(labels)
    for index, label in enumerate(labels, start=1):
        cell = sheet.cell(row=1, column=index)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center")
        sheet.column_dimensions[get_column_letter(index)].width = widths[index - 1]
    sheet.row_dimensions[1].height = 22
    sheet.freeze_panes = "A2"


def _dropdown(sheet, column_letter, values, last_row=500):
    """Tendina sulla colonna, cosi' non si scrivono valori che l'app ignora."""
    rule = DataValidation(
        type="list",
        formula1='"' + ",".join(values) + '"',
        allow_blank=True,
        showDropDown=False,  # False = la tendina si vede (openpyxl invertito)
    )
    rule.error = "Scegli uno dei valori proposti."
    rule.errorTitle = "Valore non valido"
    sheet.add_data_validation(rule)
    rule.add(f"{column_letter}2:{column_letter}{last_row}")


def build_xlsx() -> bytes:
    """Il template Excel: foglio da compilare + foglio di istruzioni."""
    book = Workbook()

    # Primo foglio: e' quello che l'importatore legge (pandas prende il
    # primo foglio). Contiene solo l'intestazione, cosi' chi importa il
    # template senza modificarlo non si ritrova aziende di esempio nel
    # database.
    sheet = book.active
    sheet.title = "Aziende"
    _header_row(sheet, [name for name, _, _ in COLUMNS], WIDTHS)
    _dropdown(sheet, "B", TYPES)
    _dropdown(sheet, "C", STATUSES)

    guide = book.create_sheet("Istruzioni")
    guide.column_dimensions["A"].width = 26
    guide.column_dimensions["B"].width = 52
    guide.column_dimensions["C"].width = 14

    rows = [
        ("Come si compila", "", ""),
        ("", "Scrivi una riga per azienda nel foglio \"Aziende\".", ""),
        ("", "Solo \"Ragione Sociale\" è obbligatoria: le altre colonne "
             "possono restare vuote.", ""),
        ("", "Non cambiare i nomi delle colonne e non spostarle: l'import "
             "le cerca per nome.", ""),
        ("", "Le colonne che non ti servono si possono lasciare vuote, "
             "ma non eliminare l'intestazione.", ""),
        ("", "", ""),
        ("Attenzione allo Stato", "", ""),
        ("", "Vengono cercate notizie SOLO per le aziende in stato "
             "\"Attiva\".", ""),
        ("", "Se lasci la colonna Stato vuota l'azienda viene importata "
             "come \"Unknown\" e non verrà mai cercata.", ""),
        ("", "Lo stato si cambia anche dopo, dalla pagina Aziende, "
             "anche per più aziende insieme.", ""),
        ("", "", ""),
        ("Le colonne", "", ""),
    ]
    for first, second, third in rows:
        guide.append([first, second, third])
        if first:
            guide.cell(row=guide.max_row, column=1).font = TITLE_FONT

    header_at = guide.max_row + 1
    guide.append(["Colonna", "A cosa serve", "Obbligatoria"])
    for index in range(1, 4):
        cell = guide.cell(row=header_at, column=index)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for name, description, required in COLUMNS:
        guide.append([name, description, "Sì" if required else "No"])

    guide.append(["", "", ""])
    guide.append(["Esempi", "", ""])
    guide.cell(row=guide.max_row, column=1).font = TITLE_FONT
    examples_at = guide.max_row + 1
    guide.append([name for name, _, _ in COLUMNS])
    for index in range(1, len(COLUMNS) + 1):
        cell = guide.cell(row=examples_at, column=index)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for example in EXAMPLES:
        guide.append(example)

    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def build_csv() -> str:
    """Variante CSV: sola intestazione.

    Senza BOM e con la virgola come separatore. Le intestazioni non hanno
    accenti, quindi Excel le apre correttamente comunque, e l'import
    riconosce da se' il separatore se poi lo risalvi con il punto e
    virgola.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\r\n")
    writer.writerow([name for name, _, _ in COLUMNS])
    return buffer.getvalue()
