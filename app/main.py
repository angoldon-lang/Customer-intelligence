"""FastAPI application entry point."""

from fastapi import FastAPI, UploadFile, File, Depends, HTTPException, Request, Body, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from urllib.parse import quote
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from datetime import datetime, timedelta
import logging
import os

from app import __version__
from app.config import settings
from app.database import init_db, get_db
from sqlalchemy import func
from app.models import Company, Cluster, NewsItem, Report, MonitoringRun, NewsSource, CompanyCluster, ClusterRecipient, SearchLog, AppSetting, SeenArticle
from app.services import settings_store
from app.services import import_template
from app.services import DataImporter, DataNormalizer, ClusterManager
from app.services.classifier import NewsClassifier
from app.services.reporter import ReportGenerator
from app.services.news_searcher import NewsSearcher
from app.services.scheduler import monitoring_scheduler
from app.services.email_sender import EmailSender
from app.providers import MockNewsProvider

# Initialize database tables
init_db()


def _check_anthropic_sdk() -> str:
    """
    Warn loudly at startup if the installed anthropic SDK is too old.

    Versions before 0.8 have no Messages API at all (only the legacy
    `client.completions`), so every classification call fails with
    "'Anthropic' object has no attribute 'messages'" - once per article,
    buried in the logs, with no other symptom than news never being
    classified. Surface it once, up front, instead.
    """
    try:
        import anthropic
        version = getattr(anthropic, "__version__", "unknown")
    except ImportError:
        print("\n  ATTENZIONE: pacchetto 'anthropic' non installato.")
        print("  Esegui: pip install -r requirements.txt\n")
        return "not installed"

    if not hasattr(anthropic.Anthropic, "messages"):
        print("\n" + "=" * 72)
        print(f"  ATTENZIONE: anthropic SDK {version} e' troppo vecchia (manca la Messages API).")
        print("  La classificazione AI delle notizie fallira' per OGNI notizia trovata.")
        print("  Risolvi con:  pip install -r requirements.txt")
        print("=" * 72 + "\n")
    return version


ANTHROPIC_SDK_VERSION = _check_anthropic_sdk()

app = FastAPI(
    title="Customer Intelligence Monitor",
    description="Monitor news and intelligence about companies",
    version=__version__,
)


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception):
    """
    Always answer with JSON, never a bare text/HTML 500.

    The dashboard does `await response.json()` on every call, so an
    unhandled server error used to surface in the browser as the useless
    "JSON.parse: unexpected character at line 1 column 1".
    """
    print(f"[ERROR] {request.method} {request.url.path}: {type(exc).__name__}: {exc}")
    return JSONResponse(status_code=500, content={"detail": f"Errore interno: {exc}"})


@app.on_event("startup")
def on_startup():
    """Load settings saved from the dashboard over the .env defaults."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        settings_store.apply_to_runtime(db)
    except Exception as e:
        print(f"[WARN] Impossibile caricare le impostazioni salvate: {e}")
    finally:
        db.close()

    # Restart the scheduler by itself when it was left on. Without this,
    # "avvia scheduler" only lasted until the next server restart, so the
    # monitoring quietly stopped running.
    if settings.SCHEDULER_ENABLED:
        hours = settings.SCHEDULER_CHECK_INTERVAL_HOURS
        monitoring_scheduler.start(hours)
        print(f"Scheduler ripristinato dalle impostazioni: ogni {hours} ore")


@app.on_event("shutdown")
def on_shutdown():
    """Stop background jobs so the process can exit cleanly on Ctrl+C."""
    monitoring_scheduler.stop()


class _HealthCheckNoise(logging.Filter):
    """Toglie dal log degli accessi il controllo di salute del container.

    Arriva ogni 30 secondi e riesce sempre: lasciarlo riempirebbe di righe
    identiche proprio la vista che si usa per seguire una scansione dal
    vivo (`docker compose logs -f app`). Se il controllo fallisse non si
    perde niente: il container risulta "unhealthy" in `docker compose ps`,
    che e' il posto dove si guarda.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_HealthCheckNoise())

# ============================================================================
# Authentication (single administrator)
# ============================================================================

# Reachable without a session: the login/setup flow itself, and static
# assets. Everything else - pages and API alike - requires one.
PUBLIC_PATHS = {"/login", "/api/auth/login", "/favicon.ico", "/healthz"}
PUBLIC_PREFIXES = ("/static/",)
# Only reachable while no administrator exists yet.
SETUP_PATHS = {"/setup", "/api/auth/setup"}


def current_user(request: Request) -> str:
    """Username of the logged-in admin, or None. Set by the middleware."""
    return getattr(request.state, "user", None)


@app.middleware("http")
async def require_login(request: Request, call_next):
    """
    Gate every request on a valid session cookie.

    Kept as a middleware rather than a per-route dependency so a route
    added later is protected by default: forgetting a dependency would
    silently expose it.
    """
    path = request.url.path
    request.state.user = None

    is_public = path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)

    # Static assets carry nothing private and are requested constantly:
    # no point opening a database session to check a cookie for them.
    if not settings.AUTH_ENABLED or path.startswith(PUBLIC_PREFIXES):
        return await call_next(request)

    from app.database import SessionLocal
    from app.services import auth

    db = SessionLocal()
    try:
        configured = auth.is_configured(db)
        if configured:
            token = request.cookies.get(auth.SESSION_COOKIE)
            request.state.user = auth.read_session_token(token, auth.get_secret(db))
    finally:
        db.close()

    # First run: nobody gets in until a password exists.
    #
    # is_public vale anche qui: /healthz deve rispondere da subito, o il
    # controllo di salute di Docker fallisce fino a quando qualcuno non
    # configura l'amministratore - e il container risulta "unhealthy"
    # proprio sull'installazione appena fatta.
    if not configured:
        if path in SETUP_PATHS or is_public:
            return await call_next(request)
        return RedirectResponse("/setup", status_code=303)

    # Once configured, setup is closed for good: otherwise anyone could
    # walk in and overwrite the credentials.
    if path in SETUP_PATHS and not request.state.user:
        return RedirectResponse("/login", status_code=303)

    if request.state.user or is_public:
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse(status_code=401, content={"detail": "Sessione scaduta o assente"})

    target = quote(path, safe="/") if path != "/" else ""
    return RedirectResponse(f"/login?next={target}" if target else "/login", status_code=303)


# Setup templates
templates = Jinja2Templates(directory="app/templates")

# Mount static files if they exist
if os.path.exists("app/static"):
    app.mount("/static", StaticFiles(directory="app/static"), name="static")

# starlette changed Jinja2Templates.TemplateResponse's signature from
# (name, context) to (request, name, context) between versions. Calling it
# the old way on a newer starlette silently misassigns arguments (the
# context dict lands where `name` is expected), which surfaces deep inside
# Jinja2 as a baffling "TypeError: unhashable type: 'dict'". Detect which
# signature is installed once, so page routes work either way.
#
# Only the oldest signature names its first parameter `name`; the versions
# that want the request first either name it `request` or accept (*args,
# **kwargs) and sort the arguments out at runtime. So anything that is not
# `name` takes the request-first call: assuming the legacy one instead still
# works but logs a DeprecationWarning on every page render.
import inspect as _inspect
_template_response_params = list(_inspect.signature(templates.TemplateResponse).parameters)
_REQUEST_FIRST = bool(_template_response_params) and _template_response_params[0] != "name"


def render(
    request: Request, name: str, context: dict = None, status_code: int = 200
) -> HTMLResponse:
    """Render a Jinja2 template, compatible with old and new starlette."""
    context = dict(context or {})
    if _REQUEST_FIRST:
        return templates.TemplateResponse(request, name, context, status_code=status_code)
    context["request"] = request
    return templates.TemplateResponse(name, context, status_code=status_code)


# ============================================================================
# Page Routes - HTML Templates
# ============================================================================

@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    """First-run page: create the administrator account."""
    return render(request, "setup.html", {"suggested_username": settings.ADMIN_USERNAME})


@app.post("/api/auth/setup")
def create_admin(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: Session = Depends(get_db),
):
    """Create the administrator - only while none exists."""
    from app.services import auth

    if auth.is_configured(db):
        raise HTTPException(status_code=403, detail="Amministratore già configurato")

    problem = auth.password_problem(password, password_confirm)
    if problem:
        return render(
            request, "setup.html",
            {"error": problem, "suggested_username": username},
            status_code=400,
        )

    auth.set_admin(db, username, password)
    return _logged_in_redirect(db, username, "/")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = None, db: Session = Depends(get_db)):
    """Login form."""
    from app.services import auth

    # Already signed in? Don't show the form again.
    token = request.cookies.get(auth.SESSION_COOKIE)
    if settings.AUTH_ENABLED and auth.read_session_token(token, auth.get_secret(db)):
        return RedirectResponse(_safe_next(next), status_code=303)

    return render(request, "login.html", {"next": _safe_next(next)})


@app.post("/api/auth/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    """Check credentials and start a session."""
    from app.services import auth

    ok, error = auth.verify_login(db, username, password)
    if not ok:
        return render(
            request, "login.html",
            {"error": error, "username": username, "next": _safe_next(next)},
            status_code=401,
        )

    return _logged_in_redirect(db, auth.get_username(db), _safe_next(next))


@app.post("/api/auth/logout")
@app.get("/logout")
def logout():
    """Drop the session cookie."""
    from app.services import auth

    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


@app.post("/api/auth/password")
def change_password(
    payload: dict = Body(...),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Change the administrator password (current password required)."""
    from app.services import auth

    current = payload.get("current_password") or ""
    new = payload.get("new_password") or ""
    confirm = payload.get("new_password_confirm")

    # Checked directly rather than through verify_login: this must not feed
    # the login lockout counter, or mistyping the current password a few
    # times would lock the admin out of the login page too.
    stored = settings_store.get_setting(db, auth.PASSWORD_HASH_KEY)
    if not auth.verify_password(current, stored or ""):
        raise HTTPException(status_code=400, detail="Password attuale non corretta")

    problem = auth.password_problem(new, confirm)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    username = (payload.get("username") or auth.get_username(db)).strip()
    auth.set_admin(db, username, new)

    # Every other session is dropped; the caller gets a fresh cookie so
    # changing the password doesn't log them out of the page they're on.
    secret = auth.rotate_secret(db)
    response = JSONResponse({
        "message": "Password aggiornata. Le altre sessioni sono state disconnesse."
    })
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.create_session_token(username, secret),
        max_age=settings.SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=settings.SESSION_COOKIE_SECURE,
    )
    return response


@app.get("/api/auth/me")
def whoami(request: Request):
    """Who is logged in - used by the header."""
    return {"username": current_user(request), "auth_enabled": settings.AUTH_ENABLED}


def _safe_next(target: str) -> str:
    """
    Only allow redirects back into this app.

    Without this, /login?next=https://evil.example would bounce the user
    off-site straight after authenticating.
    """
    if not target or not target.startswith("/") or target.startswith("//"):
        return "/"
    return target


def _logged_in_redirect(db: Session, username: str, target: str) -> RedirectResponse:
    from app.services import auth

    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.create_session_token(username, auth.get_secret(db)),
        max_age=settings.SESSION_TTL_HOURS * 3600,
        httponly=True,           # not readable from JavaScript
        samesite="lax",          # not sent on cross-site POSTs
        secure=settings.SESSION_COOKIE_SECURE,
    )
    return response


@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    """Root endpoint - dashboard."""
    return render(request, "index.html")


DASHBOARD_RANGES = {7: "7 giorni", 30: "30 giorni", 90: "90 giorni"}


@app.get("/api/dashboard")
def dashboard_data(days: int = 30, db: Session = Depends(get_db)):
    """Tutto quello che serve alla dashboard, contato dal database.

    Un endpoint solo, con i conteggi fatti in SQL: la pagina prima
    scaricava l'elenco completo di aziende, notizie, cluster e report per
    poi limitarsi a contarne le righe nel browser, e con un'anagrafica
    vera erano megabyte per mostrare quattro numeri.
    """
    if days not in DASHBOARD_RANGES:
        raise HTTPException(
            status_code=400,
            detail=f"Periodo non valido, usa uno tra {sorted(DASHBOARD_RANGES)}",
        )

    since = datetime.utcnow() - timedelta(days=days)

    def count(model, *filters):
        query = db.query(func.count(model.id))
        for condition in filters:
            query = query.filter(condition)
        return query.scalar() or 0

    # --- l'andamento giorno per giorno -------------------------------
    # Le date si contano in SQL e poi si riempiono i buchi: un giorno
    # senza notizie deve comparire come zero, non sparire dal grafico
    # facendo sembrare continuo un andamento che non lo e'.
    rows = (
        db.query(
            func.date(NewsItem.created_at).label("giorno"),
            func.count(NewsItem.id).label("quante"),
        )
        .filter(NewsItem.created_at >= since)
        .group_by("giorno")
        .all()
    )
    per_giorno = {str(riga.giorno): riga.quante for riga in rows}
    oggi = datetime.utcnow().date()
    serie = [
        {
            "date": str(oggi - timedelta(days=offset)),
            "count": per_giorno.get(str(oggi - timedelta(days=offset)), 0),
        }
        for offset in range(days - 1, -1, -1)
    ]

    def raggruppa(colonna, *filters):
        query = db.query(colonna, func.count(NewsItem.id))
        for condition in filters:
            query = query.filter(condition)
        return [
            {"label": valore or "Non classificata", "count": quante}
            for valore, quante in query.group_by(colonna).order_by(func.count(NewsItem.id).desc())
        ]

    # --- copertura: su quante aziende si e' trovato qualcosa ----------
    monitorate = count(Company, Company.status == "Attiva")
    con_notizie = (
        db.query(func.count(func.distinct(NewsItem.company_id)))
        .join(Company, Company.id == NewsItem.company_id)
        .filter(Company.status == "Attiva", NewsItem.created_at >= since)
        .scalar()
    ) or 0

    ultimo = db.query(MonitoringRun).order_by(MonitoringRun.started_at.desc()).first()

    return {
        "days": days,
        "ranges": [{"days": d, "label": l} for d, l in sorted(DASHBOARD_RANGES.items())],
        "totals": {
            "companies": count(Company),
            "companies_monitored": monitorate,
            "companies_paused": count(Company, Company.status != "Attiva"),
            "clusters": count(Cluster, Cluster.active == True),  # noqa: E712
            "news": count(NewsItem),
            "news_in_range": count(NewsItem, NewsItem.created_at >= since),
            "news_pending": count(NewsItem, NewsItem.status.in_(["New", "Needs Review"])),
            "reports": count(Report),
        },
        "per_day": serie,
        "by_category": raggruppa(NewsItem.category, NewsItem.created_at >= since),
        "by_status": raggruppa(NewsItem.status, NewsItem.created_at >= since),
        "coverage": {
            "monitored": monitorate,
            "with_news": con_notizie,
            "without_news": max(monitorate - con_notizie, 0),
        },
        "top_companies": [
            {"id": cid, "name": nome, "count": quante}
            for cid, nome, quante in (
                db.query(Company.id, Company.company_name, func.count(NewsItem.id))
                .join(NewsItem, NewsItem.company_id == Company.id)
                .filter(NewsItem.created_at >= since)
                .group_by(Company.id)
                .order_by(func.count(NewsItem.id).desc())
                .limit(6)
            )
        ],
        "scheduler": {
            "running": monitoring_scheduler.is_running,
            "run_in_progress": monitoring_scheduler.run_in_progress,
            "next_run_at": monitoring_scheduler.next_run_at(),
            "interval_hours": monitoring_scheduler.interval_hours,
        },
        "last_run": {
            "finished_at": ultimo.finished_at.isoformat() if ultimo and ultimo.finished_at else None,
            "companies_processed": ultimo.companies_processed if ultimo else 0,
            "news_found": ultimo.news_found if ultimo else 0,
            "errors_count": ultimo.errors_count if ultimo else 0,
        } if ultimo else None,
    }


@app.get("/api/admin/certificate")
def certificate_status(request: Request):
    """Com'e' messo il certificato del sito, in forma leggibile.

    Risponde alla domanda pratica: il browser avvisera' ancora? e il
    rinnovo sta funzionando?
    """
    # Il file non lo legge l'applicazione: Caddy tiene la cartella PKI a
    # 0700 perche' contiene anche le chiavi private della CA, e darle in
    # lettura a questo processo le esporrebbe. Il proxy pubblica solo la
    # radice, e qui arriva il suo indirizzo.
    download = os.getenv("CA_DOWNLOAD_URL", "").strip()

    return {
        # https:// nell'indirizzo con cui si e' arrivati qui: se il proxy
        # non c'e', questa e' la risposta onesta.
        "https": request.url.scheme == "https"
                 or request.headers.get("x-forwarded-proto") == "https",
        "local_authority": bool(download),
        "download_url": download or None,
        # Misurato sui certificati emessi davvero da questa configurazione.
        "renewal": {
            "leaf_hours": 12,
            "intermediate_days": 7,
            "root_years": 10,
            "automatic": bool(download),
        },
    }


@app.get("/healthz")
def container_health():
    """Risposta minima per il controllo di salute del container.

    Separata da /api/health, che interroga il database e richiede una
    sessione: questa non deve autenticare ne' toccare il disco, viene
    chiamata ogni 30 secondi. Le sue righe sono tolte dal log degli
    accessi (vedi _HealthCheckNoise), altrimenti coprirebbero
    l'avanzamento di una scansione quando si guardano i log dal vivo.
    """
    return {"status": "ok"}


@app.get("/api/health")
def health_check(db: Session = Depends(get_db)):
    """Health check endpoint."""
    return {
        "status": "ok",
        "database": True,
        "api": bool(settings.CLAUDE_API_KEY or settings.ANTHROPIC_API_KEY),
        "version": __version__,
        "anthropic_sdk": ANTHROPIC_SDK_VERSION,
        "anthropic_sdk_ok": NewsClassifier.sdk_supports_messages(),
        "claude_model": settings.CLAUDE_MODEL,
    }


@app.get("/api/import/template")
def download_import_template(format: str = "xlsx"):
    """Il file di esempio da compilare, scaricato dalla pagina di import.

    Registrato prima di POST /api/import solo per leggibilita': i due
    percorsi sono distinti, non si sovrappongono.
    """
    if format == "csv":
        return Response(
            content=import_template.build_csv(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition":
                    f'attachment; filename="{import_template.FILENAME_CSV}"'
            },
        )

    if format != "xlsx":
        raise HTTPException(status_code=400, detail="Formato non valido, usa xlsx o csv")

    return Response(
        content=import_template.build_xlsx(),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition":
                f'attachment; filename="{import_template.FILENAME_XLSX}"'
        },
    )


@app.post("/api/import")
async def import_data(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Import company data from Excel or CSV file."""
    importer = DataImporter()

    try:
        content = await file.read()
        result = importer.import_file(content, file.filename)

        # Save companies to database
        added_count = 0
        duplicate_count = 0
        error_companies = []

        for company_data in result["companies"]:
            try:
                existing = db.query(Company).filter_by(company_name=company_data["company_name"]).first()
                if not existing:
                    company = Company(**company_data)
                    db.add(company)
                    db.flush()
                    added_count += 1
                else:
                    duplicate_count += 1
            except IntegrityError:
                db.rollback()
                duplicate_count += 1
                error_companies.append(company_data["company_name"])

        db.commit()

        result["added_to_database"] = added_count
        result["duplicate_companies"] = duplicate_count
        if error_companies:
            result["skipped_duplicates"] = error_companies
        return result

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/companies")
def list_companies(db: Session = Depends(get_db)):
    """List all companies."""
    companies = db.query(Company).all()
    return {
        "total": len(companies),
        "companies": [
            {
                "id": c.id,
                "company_name": c.company_name,
                "relationship_type": c.relationship_type,
                "status": c.status,
                "website": c.website,
                "account_owner": c.account_owner,
            }
            for c in companies
        ]
    }


@app.put("/api/companies/{company_id}")
def update_company(
    company_id: int,
    company_name: str = None,
    relationship_type: str = None,
    status: str = None,
    company_email: str = None,
    ateco_description: str = None,
    tax_code: str = None,
    website: str = None,
    account_owner: str = None,
    db: Session = Depends(get_db)
):
    """Edit an existing company."""
    company = db.query(Company).filter_by(id=company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    for field, value in [
        ("company_name", company_name),
        ("relationship_type", relationship_type),
        ("status", status),
        ("company_email", company_email),
        ("ateco_description", ateco_description),
        ("tax_code", tax_code),
        ("website", website),
        ("account_owner", account_owner),
    ]:
        if value is not None:
            setattr(company, field, value)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="A company with this name already exists")

    return {"id": company.id, "company_name": company.company_name, "message": "Company updated successfully"}


@app.delete("/api/companies/{company_id}")
def delete_company(company_id: int, db: Session = Depends(get_db)):
    """Delete a company (and its news items / cluster assignments)."""
    company = db.query(Company).filter_by(id=company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    db.delete(company)
    db.commit()
    return {"message": "Company deleted"}


COMPANY_STATUSES = ["Attiva", "Pausa", "Needs Review", "Archiviata"]


@app.post("/api/companies/bulk-status")
def bulk_update_company_status(payload: dict = Body(...), db: Session = Depends(get_db)):
    """
    Change the status of many companies at once.

    Only companies in "Attiva" are monitored, so this is how you take a
    batch out of the search (Pausa) or put it back in.
    Body: {ids: [...], status: "Pausa"}
    """
    ids = payload.get("ids") or []
    status = payload.get("status")

    if status not in COMPANY_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Stato non valido, usa uno tra {COMPANY_STATUSES}",
        )
    if not ids:
        raise HTTPException(status_code=400, detail="Nessuna azienda selezionata")

    updated = (
        db.query(Company)
        .filter(Company.id.in_(ids))
        .update({Company.status: status}, synchronize_session=False)
    )
    db.commit()

    monitored = status == "Attiva"
    return {
        "updated": updated,
        "status": status,
        "message": (
            f"{updated} aziende impostate su '{status}': "
            + ("rientrano nel monitoraggio." if monitored else "non verranno più cercate.")
        ),
    }


@app.post("/api/companies/bulk-cluster")
def bulk_assign_cluster(payload: dict = Body(...), db: Session = Depends(get_db)):
    """
    Add many companies to a cluster in one go. Body: {ids: [...], cluster_id: N}

    A company outside every cluster never appears in any report, so this is
    the fix for what the weekly-flow guide flags.
    """
    ids = payload.get("ids") or []
    cluster_id = payload.get("cluster_id")

    if not ids:
        raise HTTPException(status_code=400, detail="Nessuna azienda selezionata")

    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster non trovato")

    existing = {
        row[0] for row in
        db.query(CompanyCluster.company_id).filter(CompanyCluster.cluster_id == cluster_id).all()
    }
    added = 0
    for company_id in ids:
        if company_id in existing:
            continue
        db.add(CompanyCluster(company_id=company_id, cluster_id=cluster_id))
        added += 1
    db.commit()

    return {
        "added": added,
        "skipped": len(ids) - added,
        "message": (
            f"{added} aziende aggiunte a '{cluster.cluster_name}'"
            + (f" ({len(ids) - added} erano già presenti)" if len(ids) - added else "")
        ),
    }


@app.post("/api/companies/bulk-delete")
def bulk_delete_companies(payload: dict = Body(...), db: Session = Depends(get_db)):
    """
    Delete many companies, with their news and cluster assignments.

    A POST rather than a DELETE with a body: bodies on DELETE are widely
    unsupported and were the source of an earlier silent failure.
    """
    ids = payload.get("ids") or []
    if not ids:
        raise HTTPException(status_code=400, detail="Nessuna azienda selezionata")

    companies = db.query(Company).filter(Company.id.in_(ids)).all()
    for company in companies:
        # Deleted one by one, not with a bulk delete(): the cascade to news
        # items and cluster links is defined on the relationship, and a bulk
        # query-level delete would bypass it and leave orphan rows.
        db.delete(company)
    db.commit()

    return {
        "deleted": len(companies),
        "message": f"{len(companies)} aziende eliminate con le loro notizie",
    }


@app.get("/api/coverage")
def get_search_coverage(status: str = None, search: str = None, db: Session = Depends(get_db)):
    """
    Per-company search coverage: last time it was searched, on which
    providers, whether anything was found, and if not why (no results vs
    blocked vs skipped as ambiguous vs error vs never searched at all).
    """
    latest_ids = (
        db.query(SearchLog.company_id, func.max(SearchLog.id).label("max_id"))
        .group_by(SearchLog.company_id)
        .subquery()
    )
    latest_logs = (
        db.query(SearchLog)
        .join(latest_ids, SearchLog.id == latest_ids.c.max_id)
        .all()
    )
    logs_by_company = {log.company_id: log for log in latest_logs}

    query = db.query(Company)
    if search:
        query = query.filter(Company.company_name.ilike(f"%{search}%"))
    companies = query.order_by(Company.company_name).all()

    # How many news items are actually stored per company, so the page can
    # link straight to them instead of only reporting the last run's count.
    stored_counts = dict(
        db.query(NewsItem.company_id, func.count(NewsItem.id))
        .group_by(NewsItem.company_id)
        .all()
    )

    # Waiting for a decision: these are what the quick-approve action on
    # this page acts on, and what holds the weekly report back.
    pending_counts = dict(
        db.query(NewsItem.company_id, func.count(NewsItem.id))
        .filter(NewsItem.status.in_(["New", "Needs Review"]))
        .group_by(NewsItem.company_id)
        .all()
    )
    approved_counts = dict(
        db.query(NewsItem.company_id, func.count(NewsItem.id))
        .filter(NewsItem.status == "Approved")
        .group_by(NewsItem.company_id)
        .all()
    )

    coverage = []
    for c in companies:
        log = logs_by_company.get(c.id)
        row_status = log.status if log else "never_searched"
        if status and status != row_status:
            continue
        coverage.append({
            "company_id": c.id,
            "company_name": c.company_name,
            "last_searched_at": log.searched_at.isoformat() if log else None,
            "status": row_status,
            "articles_found": log.articles_found if log else 0,
            "news_in_archive": stored_counts.get(c.id, 0),
            "news_pending": pending_counts.get(c.id, 0),
            "news_approved": approved_counts.get(c.id, 0),
            "providers_detail": log.providers_detail if log else None,
            "error_message": log.error_message if log else None,
        })

    return {"total": len(coverage), "coverage": coverage}


@app.delete("/api/coverage")
def clear_search_logs(only_failed: bool = True, db: Session = Depends(get_db)):
    """
    Clear the search-coverage history.

    Old rows keep showing failures from runs that are long over (rate
    limits, providers disabled mid-run). By default only those are cleared,
    so successful entries stay; pass only_failed=false to wipe everything.
    """
    query = db.query(SearchLog)
    if only_failed:
        query = query.filter(SearchLog.status.in_(["blocked", "error", "no_results"]))
    deleted = query.delete(synchronize_session=False)
    db.commit()
    return {"deleted": deleted, "message": "Storico ricerche pulito"}


@app.get("/api/clusters")
def list_clusters(db: Session = Depends(get_db)):
    """List all clusters."""
    clusters = db.query(Cluster).all()
    return {
        "total": len(clusters),
        "clusters": [
            {
                "id": c.id,
                "cluster_name": c.cluster_name,
                "cluster_type": c.cluster_type,
                "frequency": c.frequency,
                "active": c.active,
                "company_count": len(c.companies),
            }
            for c in clusters
        ]
    }


@app.post("/api/clusters")
def create_cluster(
    cluster_name: str,
    cluster_type: str = "manual",
    frequency: str = "weekly",
    db: Session = Depends(get_db)
):
    """Create new cluster."""
    manager = ClusterManager()
    cluster = manager.create_cluster(
        db,
        cluster_name=cluster_name,
        cluster_type=cluster_type,
        frequency=frequency,
    )
    return {
        "id": cluster.id,
        "cluster_name": cluster.cluster_name,
        "message": "Cluster created successfully"
    }


@app.put("/api/clusters/{cluster_id}")
def update_cluster(
    cluster_id: int,
    cluster_name: str = None,
    frequency: str = None,
    min_relevance_score: int = None,
    active: bool = None,
    send_day: int = None,
    db: Session = Depends(get_db)
):
    """Edit an existing cluster's settings.

    send_day: con frequenza settimanale, in che giorno inviare
    (0 = lunedi', 6 = domenica). -1 lo toglie e torna al comportamento a
    intervallo, sette giorni dopo l'ultimo invio.
    """
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")

    if send_day is not None:
        if send_day == -1:
            cluster.send_day = None
        elif 0 <= send_day <= 6:
            cluster.send_day = send_day
        else:
            raise HTTPException(
                status_code=400,
                detail="Giorno non valido: 0 = lunedì … 6 = domenica, -1 per toglierlo",
            )

    for field, value in [
        ("cluster_name", cluster_name),
        ("frequency", frequency),
        ("min_relevance_score", min_relevance_score),
        ("active", active),
    ]:
        if value is not None:
            setattr(cluster, field, value)

    db.commit()
    return {"id": cluster.id, "cluster_name": cluster.cluster_name, "message": "Cluster updated successfully"}


@app.delete("/api/clusters/{cluster_id}")
def delete_cluster(cluster_id: int, db: Session = Depends(get_db)):
    """Delete a cluster (and its recipients / company assignments / reports)."""
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    db.delete(cluster)
    db.commit()
    return {"message": "Cluster deleted"}


@app.get("/api/clusters/{cluster_id}/companies")
def get_cluster_companies(cluster_id: int, db: Session = Depends(get_db)):
    """List companies assigned to a cluster."""
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")

    manager = ClusterManager()
    companies = manager.get_companies_for_cluster(db, cluster_id)
    return {
        "total": len(companies),
        "companies": [
            {"id": c.id, "company_name": c.company_name, "relationship_type": c.relationship_type}
            for c in companies
        ]
    }


@app.post("/api/clusters/{cluster_id}/companies")
def add_company_to_cluster(cluster_id: int, company_id: int, db: Session = Depends(get_db)):
    """Manually assign a company to a cluster."""
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    company = db.query(Company).filter_by(id=company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    manager = ClusterManager()
    manager.assign_company_to_cluster(db, company_id, cluster_id, assignment_type="manual")
    return {"message": f"{company.company_name} added to {cluster.cluster_name}"}


@app.delete("/api/clusters/{cluster_id}/companies/{company_id}")
def remove_company_from_cluster(cluster_id: int, company_id: int, db: Session = Depends(get_db)):
    """Remove a company from a cluster."""
    assignment = db.query(CompanyCluster).filter_by(cluster_id=cluster_id, company_id=company_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Company is not in this cluster")
    db.delete(assignment)
    db.commit()
    return {"message": "Company removed from cluster"}


@app.get("/api/clusters/{cluster_id}/recipients")
def get_cluster_recipients(cluster_id: int, db: Session = Depends(get_db)):
    """List email recipients for a cluster."""
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")

    recipients = db.query(ClusterRecipient).filter_by(cluster_id=cluster_id).all()
    return {
        "total": len(recipients),
        "recipients": [
            {"id": r.id, "email": r.email, "name": r.name, "active": r.active}
            for r in recipients
        ]
    }


@app.delete("/api/clusters/{cluster_id}/recipients/{recipient_id}")
def remove_cluster_recipient(cluster_id: int, recipient_id: int, db: Session = Depends(get_db)):
    """Remove an email recipient from a cluster."""
    recipient = db.query(ClusterRecipient).filter_by(id=recipient_id, cluster_id=cluster_id).first()
    if not recipient:
        raise HTTPException(status_code=404, detail="Recipient not found")
    db.delete(recipient)
    db.commit()
    return {"message": "Recipient removed"}


@app.post("/api/auto-clusters")
def auto_create_clusters(db: Session = Depends(get_db)):
    """Auto-create clusters from company attributes."""
    manager = ClusterManager()
    companies = db.query(Company).all()
    created = manager.create_auto_clusters(db, companies)
    return {
        "created": len(created),
        "message": f"Created {len(created)} clusters"
    }


@app.post("/api/clusters/{cluster_id}/recipients")
def add_cluster_recipient(
    cluster_id: int,
    email: str,
    name: str = None,
    db: Session = Depends(get_db)
):
    """Add recipient to cluster."""
    manager = ClusterManager()
    recipient = manager.add_recipient(db, cluster_id, email, name)
    return {
        "id": recipient.id,
        "email": recipient.email,
        "message": "Recipient added successfully"
    }


@app.get("/api/news")
def list_news(
    status: str = None,
    category: str = None,
    company_id: int = None,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """List news items with optional filters."""
    query = db.query(NewsItem)

    if status:
        query = query.filter_by(status=status)
    if category:
        query = query.filter_by(category=category)
    if company_id:
        query = query.filter_by(company_id=company_id)

    total = query.count()
    news = query.order_by(NewsItem.created_at.desc()).limit(limit).all()

    return {
        "total": total,
        "returned": len(news),
        "news": [
            {
                "id": n.id,
                "title": n.title,
                "company_name": n.company.company_name if n.company else "-",
                "category": n.category,
                # url was missing here, so every "Leggi"/source link in the
                # news page rendered as undefined
                # Resolved rather than raw: a Google News /rss/ link opens
                # as XML instead of the article, and older rows still hold
                # those.
                "url": ReportGenerator.article_link(n),
                "summary": n.summary,
                "why_it_matters": n.why_it_matters,
                "suggested_action": n.suggested_action,
                "published_date": n.published_date.isoformat() if n.published_date else None,
                "relevance_score": n.relevance_score,
                "confidence_score": n.confidence_score,
                "status": n.status,
                "source_name": n.source_name,
            }
            for n in news
        ]
    }


@app.put("/api/news/{news_id}/company")
def reassign_news_company(news_id: int, company_id: int, db: Session = Depends(get_db)):
    """
    Move a news item to a different company.

    Searches match on company name, so a headline about a peer ("BPER
    Banca...") can legitimately come back under another bank. Rather than
    just rejecting it, reassign it to the company it really concerns.
    """
    news = db.query(NewsItem).filter_by(id=news_id).first()
    if not news:
        raise HTTPException(status_code=404, detail="News item not found")

    company = db.query(Company).filter_by(id=company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    news.company_id = company.id
    # The scores were computed against the old company, so they no longer
    # mean anything - flag it for a fresh classification.
    news.status = "Needs Review"
    news.confidence_score = 1
    db.commit()

    return {
        "id": news.id,
        "company_name": company.company_name,
        "message": f"Notizia riassegnata a {company.company_name}",
    }


TRIAGE_PENDING = ["New", "Needs Review"]
TRIAGE_DECISIONS = {"Approved", "Rejected"}


@app.get("/api/triage")
def triage_queue(
    min_relevance: float = 0,
    cluster_id: int = None,
    company_id: int = None,
    limit: int = 150,
    db: Session = Depends(get_db),
):
    """La coda delle notizie da validare, pronta per essere decisa.

    Tutto quello che serve per decidere arriva qui dentro - titolo,
    sintesi, perche' conta, punteggio, fonte, azienda - cosi' la pagina
    non deve chiedere altro al server per ogni notizia: con centinaia di
    voci, una chiamata per notizia e' la differenza fra scorrere e
    aspettare.
    """
    limit = max(1, min(limit, 500))

    query = (
        db.query(NewsItem, Company.company_name)
        .join(Company, Company.id == NewsItem.company_id)
        .filter(NewsItem.status.in_(TRIAGE_PENDING))
    )
    if min_relevance:
        query = query.filter(NewsItem.relevance_score >= min_relevance)
    if company_id:
        query = query.filter(NewsItem.company_id == company_id)
    if cluster_id:
        query = query.join(
            CompanyCluster, CompanyCluster.company_id == NewsItem.company_id
        ).filter(CompanyCluster.cluster_id == cluster_id)

    rimaste = query.count()

    # Prima le piu' rilevanti, e le notizie della stessa azienda vicine:
    # restare sullo stesso cliente evita di ricostruire il contesto a ogni
    # voce, che e' il costo nascosto di una coda mescolata.
    righe = (
        query.order_by(
            NewsItem.company_id,
            NewsItem.relevance_score.desc(),
            NewsItem.id.desc(),
        )
        .limit(limit)
        .all()
    )

    # Quante ne restano per ogni azienda: serve al pulsante "tutte quelle
    # di questa azienda", che e' la scorciatoia per le aziende che portano
    # solo rumore.
    per_azienda = dict(
        query.with_entities(NewsItem.company_id, func.count(NewsItem.id))
        .group_by(NewsItem.company_id)
        .all()
    )

    return {
        "remaining": rimaste,
        "returned": len(righe),
        "items": [
            {
                "id": n.id,
                "company_id": n.company_id,
                "company_name": nome,
                "company_pending": per_azienda.get(n.company_id, 1),
                "title": n.title,
                "url": n.url,
                "source_name": n.source_name,
                "published_date": n.published_date.isoformat() if n.published_date else None,
                "summary": n.summary,
                "why_it_matters": n.why_it_matters,
                "suggested_action": n.suggested_action,
                "category": n.category,
                "relevance_score": n.relevance_score,
                "status": n.status,
            }
            for n, nome in righe
        ],
    }


@app.post("/api/triage/decisions")
def triage_decisions(payload: dict = Body(...), db: Session = Depends(get_db)):
    """Applica piu' decisioni diverse in una sola chiamata.

    Body: {"decisions": [{"id": 12, "status": "Approved"}, ...]}

    Serve perche' in validazione rapida le decisioni si alternano:
    l'endpoint a stato singolo (bulk-status) obbligherebbe a una chiamata
    per ogni cambio fra approva e rifiuta, cioe' una per notizia.
    """
    decisioni = payload.get("decisions") or []
    if not decisioni:
        raise HTTPException(status_code=400, detail="Nessuna decisione da applicare")
    if len(decisioni) > 500:
        raise HTTPException(status_code=400, detail="Troppe decisioni in una sola chiamata")

    # Raggruppate per stato: due UPDATE invece di uno per notizia.
    per_stato = {}
    for d in decisioni:
        stato = d.get("status")
        if stato not in TRIAGE_DECISIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Stato non valido: {stato}. Usa {sorted(TRIAGE_DECISIONS)}",
            )
        try:
            per_stato.setdefault(stato, []).append(int(d["id"]))
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Decisione senza id valido")

    applicate = {}
    for stato, ids in per_stato.items():
        applicate[stato] = (
            db.query(NewsItem)
            .filter(NewsItem.id.in_(ids))
            .update({NewsItem.status: stato}, synchronize_session=False)
        )
    db.commit()

    rimaste = (
        db.query(func.count(NewsItem.id))
        .filter(NewsItem.status.in_(TRIAGE_PENDING))
        .scalar()
    ) or 0

    return {"applied": applicate, "total": sum(applicate.values()), "remaining": rimaste}


@app.post("/api/triage/company/{company_id}")
def triage_whole_company(company_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Decide in un colpo tutte le notizie ancora da validare di un'azienda.

    E' la scorciatoia per i clienti che portano solo rumore: senza, con
    venti notizie inutili della stessa azienda si fanno venti decisioni.
    """
    stato = payload.get("status")
    if stato not in TRIAGE_DECISIONS:
        raise HTTPException(
            status_code=400, detail=f"Stato non valido, usa {sorted(TRIAGE_DECISIONS)}"
        )

    query = db.query(NewsItem).filter(
        NewsItem.company_id == company_id,
        NewsItem.status.in_(TRIAGE_PENDING),
    )
    if payload.get("min_relevance"):
        query = query.filter(NewsItem.relevance_score >= float(payload["min_relevance"]))

    ids = [row.id for row in query.with_entities(NewsItem.id).all()]
    if not ids:
        return {"updated": 0, "ids": [], "message": "Niente da decidere per questa azienda"}

    updated = (
        db.query(NewsItem)
        .filter(NewsItem.id.in_(ids))
        .update({NewsItem.status: stato}, synchronize_session=False)
    )
    db.commit()
    return {"updated": updated, "ids": ids, "status": stato}


@app.post("/api/news/bulk-status")
def bulk_update_news_status(payload: dict = Body(...), db: Session = Depends(get_db)):
    """Approve/reject many news items at once. Body: {ids: [...], status: "..."}"""
    ids = payload.get("ids") or []
    status = payload.get("status")

    valid = ["New", "Approved", "Rejected", "Duplicate", "Needs Review", "Sent"]
    if status not in valid:
        raise HTTPException(status_code=400, detail=f"Stato non valido, usa uno tra {valid}")
    if not ids:
        raise HTTPException(status_code=400, detail="Nessuna notizia selezionata")

    updated = (
        db.query(NewsItem)
        .filter(NewsItem.id.in_(ids))
        .update({NewsItem.status: status}, synchronize_session=False)
    )
    db.commit()
    return {"updated": updated, "status": status, "message": f"{updated} notizie aggiornate"}


@app.delete("/api/news")
def delete_news(status: str = None, ids: str = None, db: Session = Depends(get_db)):
    """
    Delete news items permanently.

    Pass status=Rejected to clear out everything already rejected, or a
    comma-separated `ids` list to remove specific items.
    """
    query = db.query(NewsItem)
    if ids:
        id_list = [int(i) for i in ids.split(",") if i.strip().isdigit()]
        if not id_list:
            raise HTTPException(status_code=400, detail="Nessun id valido")
        query = query.filter(NewsItem.id.in_(id_list))
    elif status:
        query = query.filter_by(status=status)
    else:
        raise HTTPException(status_code=400, detail="Specifica status oppure ids")

    # Record them before they go, so the next run doesn't offer them again.
    # This also covers items stored before the ledger existed: they enter it
    # at the moment they're deleted, which is exactly when it matters.
    items = query.all()
    for item in items:
        NewsSearcher.remember_article(db, item.company_id, item.url, item.title)

    deleted = query.delete(synchronize_session=False)
    db.commit()
    return {
        "deleted": deleted,
        "message": (
            f"{deleted} notizie eliminate. Non verranno riproposte alle prossime ricerche."
            if settings.REMEMBER_DELETED_NEWS else f"{deleted} notizie eliminate"
        ),
    }


@app.post("/api/news/{news_id}/reclassify")
def reclassify_news(news_id: int, db: Session = Depends(get_db)):
    """
    Re-run AI classification on an existing news item.

    Useful for items saved with the neutral fallback because Claude wasn't
    reachable at monitoring time (missing/invalid API key, stale SDK).
    """
    news = db.query(NewsItem).filter_by(id=news_id).first()
    if not news:
        raise HTTPException(status_code=404, detail="News item not found")

    classifier = NewsClassifier()
    if not classifier.client:
        raise HTTPException(
            status_code=400,
            detail="Nessuna API key Claude configurata: impossibile riclassificare",
        )

    company = news.company
    try:
        classification = classifier.classify_news(
            company_name=company.company_name if company else "",
            title=news.title,
            url=news.url,
            source_name=news.source_name,
            article_text=news.summary,
            ateco_description=company.ateco_description if company else None,
            account_owner=company.account_owner if company else None,
            website=company.website if company else None,
            tax_code=company.tax_code if company else None,
        )
    except Exception as e:
        reason = NewsClassifier._fatal_reason(e)
        if reason:
            raise HTTPException(
                status_code=402,
                detail=f"{reason}. Risolvi su console.anthropic.com, poi riprova.",
            )
        raise HTTPException(status_code=502, detail=f"Classificazione fallita: {e}")

    news.summary = classification.get("summary") or news.summary
    news.category = classification.get("category", news.category)
    news.relevance_score = classification.get("relevance_score", news.relevance_score)
    news.urgency_score = classification.get("urgency_score", news.urgency_score)
    news.commercial_score = classification.get("commercial_score", news.commercial_score)
    news.risk_score = classification.get("risk_score", news.risk_score)
    news.confidence_score = classification.get("confidence_score", news.confidence_score)
    if news.status == "Needs Review":
        news.status = "New"
    db.commit()

    return {"id": news.id, "category": news.category, "message": "News reclassified"}


@app.post("/api/news/{news_id}/status")
def update_news_status(news_id: int, status: str, db: Session = Depends(get_db)):
    """Update a news item's status (Approved, Rejected, Needs Review, ...)."""
    valid_statuses = ["New", "Approved", "Rejected", "Duplicate", "Needs Review", "Sent"]
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status, must be one of {valid_statuses}")

    news = db.query(NewsItem).filter_by(id=news_id).first()
    if not news:
        raise HTTPException(status_code=404, detail="News item not found")

    news.status = status
    db.commit()
    return {"id": news.id, "status": news.status, "message": "News status updated"}


@app.get("/api/reports")
def list_reports(
    status: str = None,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """List generated reports."""
    query = db.query(Report)

    if status:
        query = query.filter_by(status=status)

    reports = query.order_by(Report.created_at.desc()).limit(limit).all()

    return {
        "total": len(reports),
        "reports": [
            {
                "id": r.id,
                "cluster_name": r.cluster.cluster_name if r.cluster else "-",
                "period_start": r.period_start.isoformat(),
                "period_end": r.period_end.isoformat(),
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "status": r.status,
                "subject": r.subject,
            }
            for r in reports
        ]
    }


@app.get("/api/reports/schedule")
def get_report_schedule(db: Session = Depends(get_db)):
    """
    Per-cluster automatic delivery schedule.

    Declared before /api/reports/{report_id} on purpose: FastAPI matches
    routes in registration order and "schedule" would otherwise be parsed
    as a report id.
    """
    from app.services.report_scheduler import (
        FREQUENCY_DAYS, DEFAULT_FREQUENCY_DAYS, GIORNI,
        cluster_is_due, last_sent_at, next_due_at,
    )

    labels = {
        "daily": "Giornaliera",
        "2-3x_week": "2-3 volte a settimana",
        "weekly": "Settimanale",
        "monthly": "Mensile",
    }

    clusters = db.query(Cluster).order_by(Cluster.cluster_name).all()
    now = datetime.utcnow()
    rows = []

    for c in clusters:
        recipients = [r.email for r in c.recipients if r.email and r.active]
        last_sent = (
            db.query(Report)
            .filter(Report.cluster_id == c.id, Report.status == "Sent")
            .order_by(Report.sent_at.desc())
            .first()
        )
        days = FREQUENCY_DAYS.get(c.frequency, DEFAULT_FREQUENCY_DAYS)
        ultimo = last_sent.sent_at if last_sent and last_sent.sent_at else None
        next_due = next_due_at(c, ultimo, now).isoformat()

        rows.append({
            "cluster_id": c.id,
            "cluster_name": c.cluster_name,
            "active": c.active,
            "frequency": c.frequency,
            "frequency_label": (
                f"Ogni {GIORNI[int(c.send_day)]}"
                if c.frequency == "weekly" and c.send_day is not None
                else labels.get(c.frequency, c.frequency or "-")
            ),
            "send_day": c.send_day,
            "period_days": days,
            "recipients": recipients,
            "recipients_count": len(recipients),
            "last_sent_at": last_sent.sent_at.isoformat() if last_sent and last_sent.sent_at else None,
            "next_due_at": next_due,
            "is_due": bool(c.active and recipients and cluster_is_due(db, c, now)),
        })

    return {
        "scheduler_running": monitoring_scheduler.is_running,
        "total": len(rows),
        "clusters": rows,
    }


@app.get("/api/reports/{report_id}")
def get_report(report_id: int, db: Session = Depends(get_db)):
    """Get a single report including its rendered HTML body (for preview)."""
    report = db.query(Report).filter_by(id=report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    return {
        "id": report.id,
        "cluster_name": report.cluster.cluster_name if report.cluster else "-",
        "period_start": report.period_start.isoformat(),
        "period_end": report.period_end.isoformat(),
        "created_at": report.created_at.isoformat() if report.created_at else None,
        "status": report.status,
        "subject": report.subject,
        "body_html": report.body_html,
    }


# ============================================================================
# Phase 2 - News Monitoring
# ============================================================================

@app.post("/api/monitoring/start")
def start_monitoring(
    interval_hours: int = None,
    db: Session = Depends(get_db)
):
    """
    Start automatic news monitoring.

    The choice is remembered, so the scheduler comes back up on its own
    after a restart and doesn't have to be switched on again each time.
    """
    # `is None`, not a truthiness check: 0 is invalid input that must be
    # refused, not quietly replaced by the default.
    hours = interval_hours if interval_hours is not None else (
        settings.SCHEDULER_CHECK_INTERVAL_HOURS or 24
    )
    if hours < 1:
        raise HTTPException(status_code=400, detail="L'intervallo minimo è 1 ora")
    if hours > 168:
        raise HTTPException(status_code=400, detail="L'intervallo massimo è 168 ore (una settimana)")

    settings_store.save_settings(db, {
        "SCHEDULER_ENABLED": True,
        "SCHEDULER_CHECK_INTERVAL_HOURS": hours,
    })
    monitoring_scheduler.start(hours)

    return {
        "status": "started",
        "interval_hours": hours,
        "next_run_at": monitoring_scheduler.next_run_at(),
        "message": f"Monitoraggio automatico attivo ogni {hours} ore",
    }


@app.post("/api/monitoring/stop")
def stop_monitoring(db: Session = Depends(get_db)):
    """Stop automatic news monitoring (and remember it's off)."""
    settings_store.save_settings(db, {"SCHEDULER_ENABLED": False})
    monitoring_scheduler.stop()
    return {
        "status": "stopped",
        "message": "Monitoraggio automatico disattivato",
    }


@app.post("/api/monitoring/run-now")
def run_monitoring_now(limit: int = None):
    """
    Start a monitoring run in the background and return immediately.

    A run can take minutes on a large company list (GDELT/GNews are
    rate-limited client-side), so this no longer blocks the HTTP request -
    poll GET /api/monitoring/status for progress and results.

    `limit` restricts this run to at most N due companies (overrides
    MAX_COMPANIES_PER_RUN for this run only) - useful to quickly test on a
    handful of companies instead of waiting on the full list.
    """
    started = monitoring_scheduler.run_now_async(limit=limit)
    if not started:
        raise HTTPException(status_code=409, detail="A monitoring run is already in progress")
    return {"status": "started", "message": "Monitoring run started in background"}


@app.get("/api/monitoring/status")
def get_monitoring_status(db: Session = Depends(get_db)):
    """Get monitoring status."""
    last_run = db.query(MonitoringRun).order_by(MonitoringRun.finished_at.desc()).first()

    return {
        "is_running": monitoring_scheduler.is_running,
        "interval_hours": monitoring_scheduler.interval_hours,
        "next_run_at": monitoring_scheduler.next_run_at(),
        "run_in_progress": monitoring_scheduler.run_in_progress,
        "classification_issue": monitoring_scheduler.last_classification_issue,
        "last_run": {
            "finished_at": last_run.finished_at.isoformat() if last_run else None,
            "companies_checked": last_run.companies_processed if last_run else 0,
            "news_found": last_run.news_found if last_run else 0,
            "news_saved": last_run.news_found if last_run else 0,
            "status": last_run.status if last_run else "Never run",
        } if last_run else {}
    }


@app.get("/api/monitoring/history")
def get_monitoring_history(limit: int = 10, db: Session = Depends(get_db)):
    """Get monitoring run history."""
    runs = db.query(MonitoringRun).order_by(MonitoringRun.finished_at.desc()).limit(limit).all()

    return {
        "total": len(runs),
        "runs": [
            {
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "companies_checked": r.companies_processed,
                "news_found": r.news_found,
                "news_saved": r.news_found,
                "status": r.status,
            }
            for r in runs
        ]
    }


PROVIDER_LABELS = {
    "google_news_rss": ("Google News RSS", "Gratuito, nessuna chiave. In genere la copertura migliore per le piccole aziende italiane."),
    "rss": ("Fonti ufficiali RSS", "Comunicati e investor relations dal sito dell'azienda: la fonte piu' affidabile."),
    "gdelt": ("GDELT", "Gratuito, nessuna chiave. Copertura ampia ma senza snippet."),
    "gnews": ("GNews.io", "Richiede GNEWS_API_KEY. Aggiunge descrizioni agli articoli."),
    "apitube": ("APITube", "A pagamento, a consumo. Articoli arricchiti: la fonte per la rassegna stampa."),
}


@app.get("/api/monitoring/providers")
def get_providers_status(db: Session = Depends(get_db)):
    """
    News sources with their state and search order, for the settings page.

    Returned in the order they are actually queried, so the settings list
    matches what the monitoring does.
    """
    rss_count = db.query(NewsSource).filter_by(source_type="rss", enabled=True).count()

    state = {
        "google_news_rss": {
            "enabled": settings.GOOGLE_NEWS_RSS_ENABLED,
            "requires_key": False, "configurable": True,
        },
        "gdelt": {
            "enabled": settings.GDELT_ENABLED,
            "requires_key": False, "configurable": True,
        },
        "gnews": {
            "enabled": bool(settings.GNEWS_API_KEY),
            "requires_key": True, "configurable": False,
            "note": None if settings.GNEWS_API_KEY else "manca GNEWS_API_KEY nel .env",
        },
        "rss": {
            "enabled": settings.RSS_ENABLED,
            "requires_key": False, "configurable": True,
            "active_feeds": rss_count,
            "note": None if rss_count else "nessun feed configurato qui sotto",
        },
        "apitube": {
            "enabled": bool(settings.APITUBE_API_KEY),
            "requires_key": True, "configurable": False,
            "fallback_only": settings.APITUBE_FALLBACK_ONLY,
            "max_requests_per_run": settings.APITUBE_MAX_REQUESTS_PER_RUN,
            "note": None if settings.APITUBE_API_KEY else "manca APITUBE_API_KEY nel .env",
        },
    }

    order = NewsSearcher.provider_order()
    providers = []
    for position, key in enumerate(order, start=1):
        label, description = PROVIDER_LABELS.get(key, (key, ""))
        providers.append({
            "key": key, "name": label, "description": description,
            "position": position, **state.get(key, {}),
        })

    # Keep the flat keys too: older callers (and the tests) read them.
    return {"providers": providers, "order": order, **state}


@app.post("/api/monitoring/providers/order")
def set_provider_order(payload: dict = Body(...), db: Session = Depends(get_db)):
    """Set the order the news sources are queried in."""
    order = payload.get("order") or []
    valid = [key for key in order if key in NewsSearcher.PROVIDER_KEYS]

    if not valid:
        raise HTTPException(status_code=400, detail="Nessuna fonte valida nell'ordine indicato")

    settings_store.save_settings(db, {"PROVIDER_ORDER": ",".join(valid)})
    return {"order": NewsSearcher.provider_order(), "message": "Ordine delle fonti aggiornato"}


@app.get("/api/workflow/status")
def get_workflow_status(db: Session = Depends(get_db)):
    """
    Everything the weekly automation needs, and what's still missing.

    Answers one question: "if I do nothing else, will a report reach my
    recipients next week?" Each step reports whether it's done and, when it
    isn't, what to do about it.
    """
    from app.services.report_scheduler import cluster_is_due

    pending_news = db.query(NewsItem).filter(
        NewsItem.status.in_(["New", "Needs Review"])
    ).count()
    approved_news = db.query(NewsItem).filter_by(status="Approved").count()

    active_companies = db.query(Company).filter_by(status="Attiva").count()
    clustered_ids = {row[0] for row in db.query(CompanyCluster.company_id).distinct()}
    unclustered = (
        db.query(Company)
        .filter(Company.status == "Attiva", ~Company.id.in_(clustered_ids or {0}))
        .count()
    )

    active_clusters = db.query(Cluster).filter_by(active=True).all()
    clusters_without_recipients = [
        c.cluster_name for c in active_clusters
        if not any(r.email and r.active for r in c.recipients)
    ]

    sender = EmailSender(db)
    smtp_problem = sender.config_problem()

    due_now = sum(
        1 for c in active_clusters
        if c.active and any(r.email and r.active for r in c.recipients)
        and cluster_is_due(db, c)
    )

    steps = [
        {
            "key": "companies",
            "title": "Aziende da monitorare",
            "done": active_companies > 0,
            "detail": f"{active_companies} aziende attive",
            "todo": "Importa l'anagrafica dalla pagina Import.",
            "link": "/upload",
        },
        {
            "key": "scheduler",
            "title": "Ricerca automatica attiva",
            "done": monitoring_scheduler.is_running,
            "detail": (
                f"Attiva ogni {monitoring_scheduler.interval_hours} ore"
                if monitoring_scheduler.is_running else "Non attiva"
            ),
            "todo": "Avvia lo scheduler in Impostazioni: senza, le notizie non si aggiornano da sole.",
            "link": "/settings",
        },
        {
            "key": "news",
            "title": "Notizie da approvare",
            "done": pending_news == 0,
            "detail": (
                f"{pending_news} in attesa, {approved_news} approvate"
                if pending_news else f"{approved_news} approvate, nessuna in attesa"
            ),
            "todo": "Approva o rifiuta le notizie in attesa: solo le approvate entrano nel report.",
            "link": "/news?status=New",
            "count": pending_news,
        },
        {
            "key": "clusters",
            "title": "Aziende assegnate a un cluster",
            "done": unclustered == 0 and active_companies > 0,
            "detail": (
                "Nessuna azienda attiva da assegnare" if not active_companies
                else f"{unclustered} aziende attive senza cluster" if unclustered
                else "Tutte le aziende attive sono in un cluster"
            ),
            "todo": "Un'azienda fuori da ogni cluster non finisce in nessun report.",
            "link": "/clusters",
            "count": unclustered,
        },
        {
            "key": "recipients",
            "title": "Destinatari configurati",
            "done": bool(active_clusters) and not clusters_without_recipients,
            "detail": (
                f"Cluster senza destinatari: {', '.join(clusters_without_recipients)}"
                if clusters_without_recipients
                else (f"{len(active_clusters)} cluster con destinatari" if active_clusters
                      else "Nessun cluster attivo")
            ),
            "todo": "Aggiungi un destinatario a ogni cluster attivo, altrimenti il report non viene inviato.",
            "link": "/clusters",
            "count": len(clusters_without_recipients),
        },
        {
            "key": "smtp",
            "title": "Invio email configurato",
            "done": smtp_problem is None,
            "detail": smtp_problem or "Configurazione SMTP completa",
            "todo": "Completa la configurazione email e usa Test SMTP per verificarla.",
            "link": "/settings",
        },
    ]

    missing = [s for s in steps if not s["done"]]
    return {
        "ready": not missing,
        "steps": steps,
        "missing_count": len(missing),
        "clusters_due_now": due_now,
        "summary": (
            "Il flusso settimanale è completo: le notizie vengono cercate, "
            "approvate e inviate ai destinatari."
            if not missing else
            f"{len(missing)} passaggi da completare perché il flusso giri da solo."
        ),
    }


@app.post("/api/workflow/approve-company/{company_id}")
def approve_company_news(
    company_id: int,
    min_relevance: int = 0,
    db: Session = Depends(get_db),
):
    """
    Approve every pending news item for one company, in one click.

    The quick path from Copertura ricerca: you've just seen that a company
    has results, and you want them in the next report without opening the
    news page and ticking them one by one.
    """
    company = db.query(Company).filter_by(id=company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Azienda non trovata")

    query = db.query(NewsItem).filter(
        NewsItem.company_id == company_id,
        NewsItem.status.in_(["New", "Needs Review"]),
    )
    if min_relevance:
        query = query.filter(NewsItem.relevance_score >= min_relevance)

    updated = query.update({NewsItem.status: "Approved"}, synchronize_session=False)
    db.commit()

    return {
        "updated": updated,
        "company": company.company_name,
        "message": (
            f"{updated} notizie approvate per {company.company_name}"
            if updated else f"Nessuna notizia in attesa per {company.company_name}"
        ),
    }


@app.get("/api/news-sources")
def list_news_sources(db: Session = Depends(get_db)):
    """List configured news sources (RSS/official feeds)."""
    sources = db.query(NewsSource).order_by(NewsSource.priority).all()
    return {
        "total": len(sources),
        "sources": [
            {
                "id": s.id,
                "source_name": s.source_name,
                "source_type": s.source_type,
                "base_url": s.base_url,
                "enabled": s.enabled,
                "priority": s.priority,
                "license_scope": s.license_scope,
            }
            for s in sources
        ]
    }


@app.post("/api/news-sources")
def create_news_source(
    source_name: str,
    base_url: str,
    source_type: str = "rss",
    priority: int = 100,
    license_scope: str = "summary_allowed",
    db: Session = Depends(get_db)
):
    """Add a news source (typically an official company/IR RSS feed)."""
    existing = db.query(NewsSource).filter_by(source_name=source_name).first()
    if existing:
        raise HTTPException(status_code=400, detail="A source with this name already exists")

    source = NewsSource(
        source_name=source_name,
        source_type=source_type,
        base_url=base_url,
        enabled=True,
        priority=priority,
        license_scope=license_scope,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return {"id": source.id, "source_name": source.source_name, "message": "Source added successfully"}


@app.post("/api/news-sources/{source_id}/toggle")
def toggle_news_source(source_id: int, db: Session = Depends(get_db)):
    """Enable/disable a news source."""
    source = db.query(NewsSource).filter_by(id=source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    source.enabled = not source.enabled
    db.commit()
    return {"id": source.id, "enabled": source.enabled}


@app.delete("/api/news-sources/{source_id}")
def delete_news_source(source_id: int, db: Session = Depends(get_db)):
    """Remove a news source."""
    source = db.query(NewsSource).filter_by(id=source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    db.delete(source)
    db.commit()
    return {"message": "Source deleted"}


# ============================================================================
# Admin / Maintenance
# ============================================================================

@app.post("/api/admin/cleanup")
def cleanup_database(days: int = 180, db: Session = Depends(get_db)):
    """
    Remove stale news items and old monitoring run history.

    News items with status Approved or Sent are kept regardless of age
    (they're curated/already used in a report); everything else older than
    `days` is removed. Old monitoring run log entries beyond the same
    window are removed too, since they're just diagnostic history.
    """
    cutoff = datetime.utcnow() - timedelta(days=days)

    deleted_news = (
        db.query(NewsItem)
        .filter(NewsItem.created_at < cutoff, NewsItem.status.notin_(["Approved", "Sent"]))
        .delete(synchronize_session=False)
    )
    deleted_runs = (
        db.query(MonitoringRun)
        .filter(MonitoringRun.started_at < cutoff)
        .delete(synchronize_session=False)
    )
    db.commit()

    return {
        "message": "Cleanup completed",
        "deleted_news_items": deleted_news,
        "deleted_monitoring_runs": deleted_runs,
        "cutoff_days": days,
    }


@app.get("/api/settings")
def get_settings(db: Session = Depends(get_db)):
    """Current settings (stored values override .env). Secrets are masked."""
    return settings_store.get_all(db)


@app.post("/api/settings")
def save_settings(payload: dict = Body(...), db: Session = Depends(get_db)):
    """Persist settings edited from the dashboard."""
    saved = settings_store.save_settings(db, payload)
    if not saved:
        raise HTTPException(status_code=400, detail="Nessuna impostazione valida da salvare")
    return {"saved": saved, "message": f"{len(saved)} impostazioni salvate"}


SEARCH_LOG_LABELS = {
    "found": "Notizie trovate",
    "no_results": "Nessun risultato",
    "blocked": "Fonte bloccata",
    "error": "Errore",
    "skipped_ambiguous": "Saltata (manca P.IVA/sito)",
    "never_searched": "Mai cercata",
}


@app.get("/api/logs")
def get_search_log(
    limit: int = 200,
    status: str = None,
    search: str = None,
    db: Session = Depends(get_db),
):
    """
    Recent search outcomes, newest first, with a per-status tally.

    One row per company per run: what was searched, on which sources, what
    came back, and the error when something went wrong.
    """
    query = (
        db.query(SearchLog, Company.company_name)
        .join(Company, Company.id == SearchLog.company_id)
    )
    if status:
        query = query.filter(SearchLog.status == status)
    if search:
        query = query.filter(Company.company_name.ilike(f"%{search}%"))

    rows = query.order_by(SearchLog.searched_at.desc()).limit(min(limit, 2000)).all()

    tally = dict(
        db.query(SearchLog.status, func.count(SearchLog.id))
        .group_by(SearchLog.status)
        .all()
    )

    return {
        "total": len(rows),
        "stored": sum(tally.values()),
        "by_status": [
            {"status": key, "label": SEARCH_LOG_LABELS.get(key, key), "count": value}
            for key, value in sorted(tally.items(), key=lambda kv: -kv[1])
        ],
        "entries": [
            {
                "id": log.id,
                "searched_at": log.searched_at.isoformat() if log.searched_at else None,
                "company_id": log.company_id,
                "company_name": name,
                "status": log.status,
                "label": SEARCH_LOG_LABELS.get(log.status, log.status),
                "articles_found": log.articles_found or 0,
                "providers_detail": log.providers_detail,
                "error_message": log.error_message,
            }
            for log, name in rows
        ],
    }


@app.get("/api/logs/runs")
def get_run_log(limit: int = 50, db: Session = Depends(get_db)):
    """History of monitoring runs: when, how many companies, how many news."""
    runs = (
        db.query(MonitoringRun)
        .order_by(MonitoringRun.started_at.desc())
        .limit(min(limit, 500))
        .all()
    )

    def duration(run):
        if not (run.started_at and run.finished_at):
            return None
        return round((run.finished_at - run.started_at).total_seconds())

    return {
        "total": len(runs),
        "runs": [
            {
                "id": r.id,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "duration_seconds": duration(r),
                "companies_processed": r.companies_processed or 0,
                "news_found": r.news_found or 0,
                "errors_count": r.errors_count or 0,
                "status": r.status,
            }
            for r in runs
        ],
    }


@app.get("/api/logs/export")
def export_search_log(kind: str = "search", db: Session = Depends(get_db)):
    """
    Download the log as CSV (kind=search or kind=runs).

    Written with the csv module rather than by joining strings: company
    names and error messages contain commas, quotes and newlines, which
    would corrupt a hand-built file.
    """
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    stamp = datetime.utcnow().strftime("%Y%m%d-%H%M")

    if kind == "runs":
        writer.writerow([
            "Inizio", "Fine", "Durata (s)", "Aziende", "Notizie", "Errori", "Stato",
        ])
        for r in db.query(MonitoringRun).order_by(MonitoringRun.started_at.desc()).all():
            seconds = (
                round((r.finished_at - r.started_at).total_seconds())
                if r.started_at and r.finished_at else ""
            )
            writer.writerow([
                r.started_at.strftime("%Y-%m-%d %H:%M:%S") if r.started_at else "",
                r.finished_at.strftime("%Y-%m-%d %H:%M:%S") if r.finished_at else "",
                seconds, r.companies_processed or 0, r.news_found or 0,
                r.errors_count or 0, r.status or "",
            ])
        filename = f"monitoraggi-{stamp}.csv"
    else:
        writer.writerow([
            "Data", "Azienda", "Esito", "Notizie trovate", "Dettaglio fonti", "Errore",
        ])
        rows = (
            db.query(SearchLog, Company.company_name)
            .join(Company, Company.id == SearchLog.company_id)
            .order_by(SearchLog.searched_at.desc())
            .all()
        )
        for log, name in rows:
            writer.writerow([
                log.searched_at.strftime("%Y-%m-%d %H:%M:%S") if log.searched_at else "",
                name,
                SEARCH_LOG_LABELS.get(log.status, log.status),
                log.articles_found or 0,
                log.providers_detail or "",
                log.error_message or "",
            ])
        filename = f"log-ricerche-{stamp}.csv"

    # BOM so Excel opens it as UTF-8 instead of mangling the accents.
    payload = "﻿" + buffer.getvalue()
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/admin/forget-seen-news")
def forget_seen_news(company_id: int = None, db: Session = Depends(get_db)):
    """
    Empty the "already seen" ledger so deleted articles can be found again.

    The escape hatch for the memory that keeps deleted news from coming
    back: if something was removed by mistake, forgetting it lets the next
    run pick it up. Pass company_id to forget only one company's history.
    """
    query = db.query(SeenArticle)
    if company_id:
        query = query.filter(SeenArticle.company_id == company_id)

    deleted = query.delete(synchronize_session=False)
    db.commit()

    return {
        "deleted": deleted,
        "message": (
            f"{deleted} notizie dimenticate: se vengono ritrovate, "
            f"torneranno in archivio alla prossima ricerca."
        ),
    }


@app.post("/api/admin/review-off-topic")
def review_off_topic_news(apply: bool = False, db: Session = Depends(get_db)):
    """
    Find stored news whose company is never named in title or summary.

    Google News relaxes quoted queries, so archives filled up with local
    news that has nothing to do with the company. This check is textual and
    free - no API calls - and by default only reports: pass apply=true to
    move the matches to "Rifiutata".

    Only items still awaiting a decision are touched: an article you
    approved or rejected by hand keeps your decision.
    """
    from app.services.classifier import NewsClassifier

    items = (
        db.query(NewsItem)
        .filter(NewsItem.status.in_(["New", "Needs Review"]))
        .all()
    )

    off_topic = []
    for item in items:
        company = item.company
        if not company:
            continue
        if NewsClassifier.name_appears(company.company_name, item.title, item.summary):
            continue
        off_topic.append(item)

    if apply:
        for item in off_topic:
            item.status = "Rejected"
        db.commit()

    examples = [
        {"title": i.title[:90], "company": i.company.company_name}
        for i in off_topic[:10]
    ]

    return {
        "checked": len(items),
        "off_topic": len(off_topic),
        "applied": apply,
        "examples": examples,
        "message": (
            f"{len(off_topic)} notizie su {len(items)} spostate in 'Rifiutate': "
            f"l'azienda non è mai nominata."
            if apply else
            f"{len(off_topic)} notizie su {len(items)} non nominano mai l'azienda. "
            f"Rilancia con 'applica' per spostarle in 'Rifiutate'."
        ),
    }


@app.post("/api/admin/fix-news-urls")
def fix_news_urls(db: Session = Depends(get_db)):
    """
    Repair Google News links already stored with the /rss/ path.

    Those open as raw RSS XML ("Questo feed non e' disponibile.") instead of
    redirecting to the article; new items are normalized on save, this fixes
    the ones saved before.
    """
    from app.providers.google_news_rss import GoogleNewsRSSProvider

    # Two independent repairs: a Google News link to decode, and/or a
    # summary still holding raw <description> markup. A row can need either,
    # so don't gate the summary fix behind the URL filter.
    affected = db.query(NewsItem).filter(
        NewsItem.url.like("%news.google.com%") | NewsItem.summary.like("%<%")
    ).all()

    fixed = 0
    cleaned = 0
    for item in affected:
        # Pass the title so undecodable (newer) ids can still fall back to a
        # search on the headline instead of staying on a dead feed link.
        new_url = GoogleNewsRSSProvider.normalize_article_url(item.url, item.title)
        if new_url and new_url != item.url:
            item.url = new_url
            fixed += 1
        # Older rows stored the raw <description> markup as the summary.
        clean = GoogleNewsRSSProvider.clean_summary(item.summary, item.title)
        if clean != item.summary:
            item.summary = clean
            cleaned += 1
    db.commit()

    return {
        "fixed": fixed,
        "cleaned_summaries": cleaned,
        "message": f"{fixed} link corretti, {cleaned} sommari ripuliti (su {len(affected)} notizie)",
    }


@app.post("/api/admin/reset")
def reset_system(confirm: str = "", db: Session = Depends(get_db)):
    """
    Wipe ALL data (companies, clusters, news, reports, sources, run history)
    while keeping the schema intact. Irreversible - requires confirm=RESET.
    """
    if confirm != "RESET":
        raise HTTPException(status_code=400, detail="Pass confirm=RESET to actually wipe all data")

    # Children before parents, to satisfy SQLite's foreign key constraints.
    for model in [NewsItem, CompanyCluster, ClusterRecipient, Report, MonitoringRun, NewsSource, Cluster, Company]:
        db.query(model).delete(synchronize_session=False)
    db.commit()

    return {"message": "All data has been reset"}


# ============================================================================
# Phase 3 - Email Sending
# ============================================================================

@app.post("/api/reports/{report_id}/send")
def send_report(
    report_id: int,
    db: Session = Depends(get_db)
):
    """Send report to recipients."""
    report = db.query(Report).filter_by(id=report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    # Get cluster recipients
    recipients = [r.email for r in report.cluster.recipients if r.email and r.active]
    if not recipients:
        cluster_name = report.cluster.cluster_name if report.cluster else "?"
        raise HTTPException(
            status_code=400,
            detail=(
                f"Nessun destinatario configurato per il cluster '{cluster_name}'. "
                f"Aggiungine uno dalla pagina Cluster > Dettagli."
            ),
        )

    # Send email
    sender = EmailSender(db)
    result = sender.send_report(
        to_emails=recipients,
        subject=report.subject,
        html_content=report.body_html or "<p>Report content</p>",
        text_content=report.body_text or "Report content"
    )

    if result['success']:
        report.status = 'Sent'
        report.sent_at = datetime.utcnow()
        db.commit()

        return {
            "status": "sent",
            "recipients": len(recipients),
            "message": f"Report sent to {len(recipients)} recipients"
        }
    else:
        raise HTTPException(status_code=400, detail=result['error'])


@app.post("/api/reports/send-due")
def send_due_reports_now(force: bool = False, db: Session = Depends(get_db)):
    """
    Generate and email reports for clusters that are due.

    Runs automatically once a day when the scheduler is on; this endpoint
    is the manual trigger. `force=true` sends regardless of the schedule.
    """
    from app.services.report_scheduler import send_due_reports
    return send_due_reports(db, force=force)


@app.post("/api/branding/logo")
async def upload_brand_logo(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Upload the logo shown at the top of every report email."""
    from app.services import branding

    content = await file.read()
    try:
        saved = branding.save_logo(db, content, file.content_type, file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"filename": saved, "message": "Logo caricato: comparirà in cima ai report."}


@app.delete("/api/branding/logo")
def delete_brand_logo(db: Session = Depends(get_db)):
    """Remove the report logo."""
    from app.services import branding

    removed = branding.remove_logo(db)
    return {
        "removed": removed,
        "message": "Logo rimosso" if removed else "Nessun logo da rimuovere",
    }


@app.get("/api/branding")
def get_brand_settings(db: Session = Depends(get_db)):
    """Current report branding, for the settings form."""
    from app.services import branding

    brand = branding.get_branding(db)
    logo = brand.pop("logo_path", None)
    brand.pop("logo_cid", None)
    # The browser needs a URL, not a filesystem path.
    brand["logo_url"] = f"/static/branding/{os.path.basename(logo)}" if logo else None
    return brand


@app.post("/api/reports/preview")
def preview_report(cluster_id: int = None, db: Session = Depends(get_db)):
    """
    Render a report with the current branding, without saving or sending.

    Lets the customisation be checked against a real report instead of
    guessing what the email will look like.
    """
    from app.services.branding import get_branding

    cluster = (
        db.query(Cluster).filter_by(id=cluster_id).first() if cluster_id
        else db.query(Cluster).filter_by(active=True).first()
    )
    if not cluster:
        raise HTTPException(
            status_code=400,
            detail="Nessun cluster disponibile: creane uno per vedere l'anteprima.",
        )

    period_end = datetime.utcnow()
    period_start = period_end - timedelta(days=7)

    company_ids = [cc.company_id for cc in cluster.companies]
    news_items = []
    if company_ids:
        news_items = (
            db.query(NewsItem)
            .filter(NewsItem.company_id.in_(company_ids))
            .order_by(NewsItem.relevance_score.desc())
            .limit(3)
            .all()
        )

    generator = ReportGenerator()
    html = generator._generate_html_report(
        cluster, news_items, period_start, period_end, get_branding(db)
    )
    return {"cluster_name": cluster.cluster_name, "items": len(news_items), "html": html}


@app.post("/api/email/test-smtp")
def test_smtp_connection(db: Session = Depends(get_db)):
    """Test SMTP connection."""
    sender = EmailSender(db)
    result = sender.test_connection()

    return result


@app.post("/api/claude/test")
def test_claude_api():
    """Test the configured Claude API key with a minimal request."""
    if not (settings.CLAUDE_API_KEY or settings.ANTHROPIC_API_KEY):
        return {"success": False, "error": "Nessuna API key configurata (CLAUDE_API_KEY / ANTHROPIC_API_KEY)"}

    try:
        from anthropic import Anthropic
        client = Anthropic(api_key=settings.CLAUDE_API_KEY or settings.ANTHROPIC_API_KEY)
        client.messages.create(
            model="claude-sonnet-5",
            max_tokens=10,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": "ping"}],
        )
        return {"success": True, "message": "Connessione a Claude riuscita"}
    except Exception as e:
        reason = NewsClassifier._fatal_reason(e)
        if reason:
            return {"success": False, "error": f"{reason} - vedi console.anthropic.com (Plans & Billing)"}
        return {"success": False, "error": str(e)}


@app.post("/api/email/send-alert")
def send_alert_email(
    news_id: int,
    recipient_email: str,
    db: Session = Depends(get_db)
):
    """Send urgent alert email for critical news."""
    news = db.query(NewsItem).filter_by(id=news_id).first()
    if not news:
        raise HTTPException(status_code=404, detail="News not found")

    sender = EmailSender(db)
    result = sender.send_alert(
        to_email=recipient_email,
        company_name=news.company.company_name,
        news_title=news.title,
        risk_score=news.risk_score
    )

    if result['success']:
        return {"status": "sent", "message": "Alert sent successfully"}
    else:
        raise HTTPException(status_code=400, detail=result['error'])


@app.post("/api/reports/generate")
def generate_report(
    cluster_id: int,
    days_back: int = 7,
    db: Session = Depends(get_db)
):
    """Generate report for cluster."""
    cluster = db.query(Cluster).filter_by(id=cluster_id).first()
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")

    period_end = datetime.utcnow()
    period_start = period_end - timedelta(days=days_back)

    generator = ReportGenerator()
    report = generator.generate_cluster_report(db, cluster, period_start, period_end)

    return {
        "id": report.id,
        "cluster_name": cluster.cluster_name,
        "status": report.status,
        "message": "Report generated successfully"
    }


@app.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request):
    """Upload page."""
    return render(request, "upload.html")


@app.get("/companies", response_class=HTMLResponse)
def companies_page(request: Request):
    """Companies management page."""
    return render(request, "companies.html")


@app.get("/coverage", response_class=HTMLResponse)
def coverage_page(request: Request):
    """Com'e' andata la ricerca, azienda per azienda.

    Solo diagnosi. Il giro settimanale sta in /flow e la validazione delle
    notizie in /triage: erano tutti e tre su questa pagina, e cercare un
    errore di una fonte significava passare in mezzo all'approvazione
    delle notizie.
    """
    return render(request, "coverage.html")


@app.get("/flow", response_class=HTMLResponse)
def flow_page(request: Request):
    """Lo stato del giro settimanale: cosa manca perche' giri da solo."""
    return render(request, "flow.html")


@app.get("/triage", response_class=HTMLResponse)
def triage_page(request: Request):
    """Validazione rapida: una notizia alla volta, da tastiera."""
    return render(request, "triage.html")


@app.get("/clusters", response_class=HTMLResponse)
def clusters_page(request: Request):
    """Clusters configuration page."""
    return render(request, "clusters.html")


@app.get("/news", response_class=HTMLResponse)
def news_page(request: Request):
    """News management page."""
    return render(request, "news.html")


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request):
    """Reports management page."""
    return render(request, "reports.html")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """Settings page."""
    return render(request, "settings.html")


@app.get("/debug", response_class=HTMLResponse)
def debug_page(request: Request):
    """Log, storico dei monitoraggi, manutenzione e info di sistema.

    Tenuta fuori da Impostazioni di proposito: qui non si configura
    niente, si guarda cosa e' successo. Mescolate, le due cose rendevano
    la pagina di configurazione lunga e difficile da leggere.
    """
    return render(request, "debug.html")


# /monitoring stays disabled: not a bug (the "unhashable dict" issue that
# originally broke it was a starlette API mismatch in render(), now fixed
# above for every page) - its controls were simply moved into Impostazioni
# (/settings) to avoid a duplicate UI. app/templates/monitoring.html is
# unused but left in place in case it's wanted back as a dedicated page.
# @app.get("/monitoring", response_class=HTMLResponse)
# def monitoring_page(request: Request):
#     """Monitoring page."""
#     return render(request, "monitoring.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=settings.HOST, port=settings.PORT)
