"""Base class for news source providers."""

import re
from abc import ABC, abstractmethod
from typing import List, Dict, Any
from dataclasses import dataclass
from datetime import datetime

# Chiavi passate nella query: il testo dell'eccezione di requests contiene
# l'URL completo, e finirebbe cosi' com'e' nel log delle ricerche, che si
# scarica in CSV. GNews, per esempio, manda la chiave come "apikey=".
_SECRET_IN_URL = re.compile(
    r"((?:api_?key|apikey|token|access_token|key|secret)=)[^&\s'\"]+",
    re.IGNORECASE,
)

_ERROR_MAX_LENGTH = 160


def describe_request_error(exc: Exception, timeout: int = None) -> str:
    """Perche' la chiamata e' fallita, in forma leggibile e senza segreti.

    Finisce nel log delle ricerche, che esiste proprio per dire cosa non ha
    funzionato: registrare "request exception" per qualunque guasto - rete
    assente, DNS, TLS, timeout, HTTP 500, risposta non JSON - lascia chi
    legge senza niente in mano.
    """
    import requests

    detail = _SECRET_IN_URL.sub(r"\1***", str(exc)).strip()

    if isinstance(exc, requests.Timeout):
        etichetta = f"timeout dopo {timeout}s" if timeout else "timeout"
    elif isinstance(exc, requests.exceptions.SSLError):
        etichetta = "errore TLS"
    elif isinstance(exc, requests.exceptions.ConnectionError):
        # Copre DNS, rete assente e connessione rifiutata: la differenza
        # sta nel dettaglio, non nel tipo.
        etichetta = "connessione fallita"
    elif isinstance(exc, requests.HTTPError):
        code = getattr(exc.response, "status_code", None)
        etichetta = f"HTTP {code}" if code else "errore HTTP"
    elif isinstance(exc, ValueError):
        etichetta = "risposta non in formato JSON"
    else:
        etichetta = type(exc).__name__

    if not detail:
        return etichetta
    if len(detail) > _ERROR_MAX_LENGTH:
        detail = detail[:_ERROR_MAX_LENGTH - 1].rstrip() + "…"
    return f"{etichetta}: {detail}"


@dataclass
class NewsArticle:
    """Article metadata and content."""

    title: str
    url: str
    source_name: str
    source_type: str
    published_date: datetime
    summary: str = None
    content: str = None
    access_status: str = "available"
    license_scope: str = "metadata_only"


class NewsSourceProvider(ABC):
    """Abstract base class for news source providers."""

    # When True, the searcher consults this provider only for companies the
    # other providers found nothing for. Metered/paid sources set this so
    # their quota is spent where the free ones came up empty.
    fallback_only = False

    @abstractmethod
    def search_company_news(self, company_name: str, keywords: List[str] = None) -> List[NewsArticle]:
        """
        Search for news about a company.

        Args:
            company_name: Name of company to search
            keywords: Optional keywords to refine search

        Returns:
            List of NewsArticle objects
        """
        pass

    @abstractmethod
    def fetch_article_metadata(self, url: str) -> Dict[str, Any]:
        """
        Fetch metadata about an article.

        Returns:
            Dict with title, published_date, summary, etc.
        """
        pass

    @abstractmethod
    def fetch_article_content(self, url: str) -> str:
        """
        Fetch full article content.

        Returns:
            Article text or None if not accessible
        """
        pass

    @abstractmethod
    def check_access(self) -> bool:
        """
        Check if provider is accessible.

        Returns:
            True if provider is working
        """
        pass

    def is_enabled(self) -> bool:
        """Check if provider is enabled."""
        return True
