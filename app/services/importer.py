"""Data importer for Excel and CSV files."""

import io
from typing import List, Dict, Any
import pandas as pd
from app.services.normalizer import DataNormalizer


class DataImporter:
    """Import company data from Excel or CSV files."""

    REQUIRED_COLUMNS = ["Ragione Sociale"]
    OPTIONAL_COLUMNS = [
        "Tipo",
        "Stato",
        "Codice Cliente",
        "E-Mail",
        "Codice Ateco",
        "Codice Fiscale",
        "Sito Web",
        "Referente Commerciale",
    ]

    def __init__(self):
        self.normalizer = DataNormalizer()

    def import_file(self, file_content: bytes, filename: str) -> Dict[str, Any]:
        """
        Import company data from file.

        Args:
            file_content: File bytes
            filename: Original filename

        Returns:
            Dict with parsed companies and metadata
        """
        if filename.endswith(".xlsx") or filename.endswith(".xls"):
            # dtype=str keeps numeric-looking columns (P.IVA, codice fiscale,
            # CAP with leading zeros) as text instead of pandas silently
            # casting them to float and mangling/truncating the digits.
            df = pd.read_excel(io.BytesIO(file_content), dtype=str)
        elif filename.endswith(".csv"):
            text, encoding = self._decode_csv(file_content)
            df = pd.read_csv(
                io.StringIO(text),
                dtype=str,
                sep=self._detect_separator(text),
            )
            result = self._process_dataframe(df)
            if encoding != "utf-8":
                # Se l'ipotesi fosse sbagliata ce ne si accorge dai nomi con
                # caratteri strani, e sapere da dove arrivano aiuta.
                result["validation_warnings"].append(
                    f"Il file non era in UTF-8: interpretato come {encoding}. "
                    "Controlla che le lettere accentate siano corrette; se non "
                    "lo sono, risalvalo da Excel scegliendo \"CSV UTF-8\"."
                )
            return result
        else:
            raise ValueError(f"Unsupported file format: {filename}")

        return self._process_dataframe(df)

    @staticmethod
    def _decode_csv(file_content: bytes) -> tuple[str, str]:
        """Il testo del CSV, qualunque sia la codifica con cui e' stato salvato.

        Excel salva i CSV nella codifica del sistema, non in UTF-8, e un
        file cosi' faceva fallire l'intero import con un messaggio
        incomprensibile ("'utf-8' codec can't decode byte 0x88").

        Restituisce anche quale codifica e' stata usata, per poterlo dire a
        chi importa.
        """
        # utf-8-sig copre il caso normale e toglie l'eventuale BOM, che
        # altrimenti si attacca al nome della prima colonna
        # ("﻿Ragione Sociale") rendendola introvabile. Una sequenza non
        # valida fa fallire la decodifica, e si passa oltre.
        try:
            return file_content.decode("utf-8-sig"), "utf-8"
        except UnicodeDecodeError:
            pass

        if file_content[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return file_content.decode("utf-16"), "utf-16"

        # Restano le due codifiche a un byte che Excel usa, e si
        # distinguono da dove mettono le lettere accentate:
        #   Mac Roman (Excel per Mac):      a' = 0x88, e' = 0x8E
        #   Windows-1252 (Excel Windows):   a' = 0xE0, e' = 0xE9
        # In un testo italiano gli accenti sono frequenti, quindi vince
        # l'intervallo piu' popolato.
        mac_like = sum(1 for byte in file_content if 0x80 <= byte <= 0x9F)
        windows_like = sum(1 for byte in file_content if 0xC0 <= byte <= 0xFF)
        candidates = (
            ("mac_roman", "cp1252") if mac_like > windows_like
            else ("cp1252", "mac_roman")
        )
        for encoding in candidates:
            try:
                return file_content.decode(encoding), encoding
            except UnicodeDecodeError:
                continue

        # latin-1 accetta qualsiasi byte: meglio qualche carattere sbagliato
        # in un nome che un import che si rifiuta di partire.
        return file_content.decode("latin-1"), "latin-1"

    @staticmethod
    def _detect_separator(text: str) -> str:
        """Quale separatore usa questo CSV, deciso dalla riga di intestazione.

        Serve perche' Excel in italiano salva i CSV con il punto e virgola:
        letti assumendo la virgola finivano tutti in una sola colonna,
        "Ragione Sociale" non veniva trovata e l'import restituiva zero
        aziende senza segnalare niente.

        Il riconoscimento automatico di pandas (`sep=None`) qui non va bene:
        su un file a una sola colonna - un elenco di soli nomi, il caso piu'
        semplice - non trova nessun separatore e solleva un errore. Contare
        i candidati nell'intestazione copre entrambi i casi, e con zero
        occorrenze la virgola lascia il file su una colonna, che e' giusto.
        """
        try:
            header = text.splitlines()[0]
        except IndexError:  # file vuoto
            return ","

        counts = {sep: header.count(sep) for sep in (";", "\t", ",")}
        best = max(counts, key=counts.get)
        return best if counts[best] else ","

    def _process_dataframe(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Process DataFrame: clean, normalize, and validate.

        Returns:
            Dict with companies and validation results
        """
        result = {
            "companies": [],
            "validation_errors": [],
            "validation_warnings": [],
            "total_rows": len(df),
            "processed_rows": 0,
            "skipped_rows": 0,
        }

        # Strip whitespace from column names
        df.columns = df.columns.str.strip()

        # Remove completely empty rows
        df = df.dropna(how="all")

        # Remove duplicate headers
        df = self._remove_duplicate_headers(df)

        for idx, row in df.iterrows():
            try:
                company = self._process_row(row)
                if company:
                    result["companies"].append(company)
                    result["processed_rows"] += 1
                else:
                    result["skipped_rows"] += 1
            except Exception as e:
                result["validation_errors"].append(f"Row {idx}: {str(e)}")
                result["skipped_rows"] += 1

        # Normalize all companies
        for company in result["companies"]:
            self.normalizer.normalize_company(company)

        # Check for duplicates
        duplicates = self._find_duplicates(result["companies"])
        if duplicates:
            result["validation_warnings"].append(f"Found {len(duplicates)} potential duplicates")

        return result

    def _remove_duplicate_headers(self, df: pd.DataFrame) -> pd.DataFrame:
        """Remove data rows that just repeat the column header names.

        Some Excel exports embed the header line again as a data row
        (e.g. copy-pasted sheets). Compare against the real column names,
        not against the first data row - comparing to df.iloc[0] would
        always match row 0 against itself and silently drop it.
        """
        if len(df) == 0:
            return df

        header_values = [str(c).strip() for c in df.columns]

        def is_header_row(row) -> bool:
            return [self._clean_value(v) or "" for v in row.tolist()] == header_values

        mask = df.apply(is_header_row, axis=1)
        return df[~mask].reset_index(drop=True)

    @staticmethod
    def _clean_value(value: Any) -> str | None:
        """Convert a pandas cell to a clean string, treating NaN/empty as None."""
        if pd.isna(value):
            return None
        text = str(value).strip()
        return text or None

    def _process_row(self, row: pd.Series) -> Dict[str, Any] | None:
        """
        Process single row.

        Returns:
            Company dict or None if row is invalid
        """
        # Check required field
        company_name = self._clean_value(row.get("Ragione Sociale"))
        if not company_name:
            return None

        company = {
            "company_name": company_name,
            "relationship_type": self._clean_value(row.get("Tipo")) or "Unknown",
            "status": self._clean_value(row.get("Stato")) or "Unknown",
            "internal_customer_code": self._clean_value(row.get("Codice Cliente")),
            "company_email": self._clean_value(row.get("E-Mail")),
            "ateco_description": self._clean_value(row.get("Codice Ateco")),
            "tax_code": self._clean_value(row.get("Codice Fiscale")),
            "website": self._clean_value(row.get("Sito Web")),
            "account_owner": self._clean_value(row.get("Referente Commerciale")),
            "enrichment_status": "pending",
        }

        return company

    def _find_duplicates(self, companies: List[Dict]) -> List[List[Dict]]:
        """Find potential duplicate companies."""
        duplicates = []
        seen = {}

        for company in companies:
            name_lower = company["company_name"].lower()
            if name_lower in seen:
                # Found duplicate
                if name_lower not in [d[0]["company_name"].lower() for d in duplicates]:
                    duplicates.append([seen[name_lower], company])
                else:
                    # Add to existing duplicate group
                    for dup_group in duplicates:
                        if dup_group[0]["company_name"].lower() == name_lower:
                            dup_group.append(company)
                            break
            else:
                seen[name_lower] = company

        return duplicates
