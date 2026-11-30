"""Il riepilogo che arriva all'amministratore quando ci sono notizie nuove.

Non e' il report ai destinatari: quello racconta le notizie. Questo dice
*cosa c'e' da fare* - quante aspettano una scelta, cosa ha smesso di
funzionare, quali cluster partono senza destinatari - e porta direttamente
alle pagine dove si fa.
"""

from datetime import datetime, timedelta
from html import escape
from typing import Any, Dict, List

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Cluster, ClusterRecipient, Company, NewsItem, SearchLog

# Se mandassimo un riepilogo a ogni giro, anche quando non e' successo
# niente, finirebbe fra le email che non si aprono piu'.
SOGLIA_MINIMA = 1


def raccogli(db: Session, base_url: str = "", ore: int = 24) -> Dict[str, Any]:
    """Cosa dire all'amministratore, contato dal database."""
    da = datetime.utcnow() - timedelta(hours=ore)

    nuove = (
        db.query(func.count(NewsItem.id))
        .filter(NewsItem.created_at >= da)
        .scalar()
    ) or 0

    da_validare = (
        db.query(func.count(NewsItem.id))
        .filter(NewsItem.status.in_(["New", "Needs Review"]))
        .scalar()
    ) or 0

    alta_rilevanza = (
        db.query(func.count(NewsItem.id))
        .filter(
            NewsItem.status.in_(["New", "Needs Review"]),
            NewsItem.relevance_score >= 7,
        )
        .scalar()
    ) or 0

    # Fonti che hanno smesso di rispondere: il motivo per cui un giro
    # trova poco non si capisce guardando le notizie, si capisce qui.
    errori = (
        db.query(SearchLog.error_message, func.count(SearchLog.id))
        .filter(SearchLog.searched_at >= da, SearchLog.status == "error")
        .group_by(SearchLog.error_message)
        .order_by(func.count(SearchLog.id).desc())
        .limit(3)
        .all()
    )

    # Cluster attivi senza nessun destinatario: generano un report che non
    # parte, e la cosa non si nota finche' qualcuno non la cerca.
    con_destinatari = {
        r.cluster_id
        for r in db.query(ClusterRecipient.cluster_id)
        .filter(ClusterRecipient.active == True)  # noqa: E712
        .distinct()
    }
    cluster_muti = [
        c.cluster_name
        for c in db.query(Cluster).filter(Cluster.active == True).all()  # noqa: E712
        if c.id not in con_destinatari
    ]

    # Aziende che non si possono cercare: senza sito ne' partita IVA la
    # ricerca le salta, e restano invisibili per sempre.
    da_arricchire = (
        db.query(func.count(Company.id))
        .filter(
            Company.status == "Attiva",
            (Company.website.is_(None) | (Company.website == "")),
            (Company.tax_code.is_(None) | (Company.tax_code == "")),
        )
        .scalar()
    ) or 0

    return {
        "nuove": nuove,
        "da_validare": da_validare,
        "alta_rilevanza": alta_rilevanza,
        "errori": [(m or "errore non registrato", q) for m, q in errori],
        "cluster_senza_destinatari": cluster_muti,
        "aziende_da_arricchire": da_arricchire,
        "ore": ore,
        "base_url": (base_url or "").rstrip("/"),
    }


def vale_la_pena(dati: Dict[str, Any]) -> bool:
    """Se c'e' davvero qualcosa da dire.

    Un riepilogo che arriva anche quando non e' successo niente smette di
    essere letto, e con lui anche quelli che contano.
    """
    return dati["nuove"] >= SOGLIA_MINIMA


def _azioni(dati: Dict[str, Any]) -> List[Dict[str, str]]:
    """Le cose da fare, in ordine di urgenza, ognuna con dove si fa."""
    azioni = []

    if dati["da_validare"]:
        dettaglio = f'{dati["da_validare"]} notizie aspettano una tua scelta'
        if dati["alta_rilevanza"]:
            dettaglio += f', di cui {dati["alta_rilevanza"]} ad alta rilevanza'
        azioni.append({
            "titolo": "Valida le notizie",
            "dettaglio": dettaglio + ".",
            "link": "/triage",
            "pulsante": "Apri la validazione rapida",
        })

    if dati["cluster_senza_destinatari"]:
        nomi = ", ".join(dati["cluster_senza_destinatari"][:3])
        altri = len(dati["cluster_senza_destinatari"]) - 3
        azioni.append({
            "titolo": "Cluster senza destinatari",
            "dettaglio": (
                f"Il report di {nomi}{f' e altri {altri}' if altri > 0 else ''} "
                "viene generato ma non parte: manca chi deve riceverlo."
            ),
            "link": "/clusters",
            "pulsante": "Aggiungi i destinatari",
        })

    if dati["errori"]:
        primo, quante = dati["errori"][0]
        azioni.append({
            "titolo": "Una fonte non ha risposto",
            "dettaglio": f"{quante} ricerche fallite: {primo}",
            "link": "/coverage",
            "pulsante": "Vedi la copertura",
        })

    if dati["aziende_da_arricchire"]:
        azioni.append({
            "titolo": "Aziende non cercabili",
            "dettaglio": (
                f'{dati["aziende_da_arricchire"]} aziende attive non hanno né sito '
                "né partita IVA: la ricerca le salta."
            ),
            "link": "/companies",
            "pulsante": "Completa l'anagrafica",
        })

    return azioni


def componi(dati: Dict[str, Any]) -> Dict[str, str]:
    """Oggetto, HTML e testo del riepilogo."""
    azioni = _azioni(dati)
    base = dati["base_url"]

    if dati["alta_rilevanza"]:
        oggetto = (
            f'{dati["nuove"]} notizie nuove, {dati["alta_rilevanza"]} da guardare subito'
        )
    else:
        oggetto = f'{dati["nuove"]} notizie nuove da validare'

    def riquadro(numero, etichetta):
        return (
            '<td width="33%" style="padding:14px 10px;text-align:center;background:#f8fafc;'
            'border:1px solid #e2e8f0;border-radius:10px;">'
            f'<div style="font-size:24px;font-weight:700;color:#0f172a;line-height:1.1;">{numero}</div>'
            f'<div style="font-size:11px;color:#64748b;text-transform:uppercase;'
            f'letter-spacing:.04em;margin-top:4px;">{etichetta}</div></td>'
        )

    azioni_html = ""
    for a in azioni:
        href = escape(base + a["link"], quote=True) if base else ""
        pulsante = (
            f'<a href="{href}" style="display:inline-block;margin-top:8px;padding:8px 14px;'
            f'background:#4f46e5;color:#ffffff;border-radius:8px;font-size:13px;'
            f'font-weight:600;text-decoration:none;">{escape(a["pulsante"], quote=False)} &rarr;</a>'
            if href else ""
        )
        azioni_html += f"""
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
               style="margin:0 0 14px;">
          <tr><td style="border-left:3px solid #4f46e5;padding:0 0 0 14px;">
            <p style="margin:0 0 4px;font-size:15px;font-weight:650;color:#0f172a;">
              {escape(a["titolo"], quote=False)}</p>
            <p style="margin:0;font-size:13.5px;line-height:1.55;color:#475569;">
              {escape(a["dettaglio"], quote=False)}</p>
            {pulsante}
          </td></tr>
        </table>"""

    if not azioni:
        azioni_html = (
            '<p style="margin:0;padding:20px;text-align:center;background:#f0fdf4;'
            'border-radius:10px;color:#166534;font-size:14px;">'
            'Niente in sospeso: le notizie nuove sono già tutte sistemate.</p>'
        )

    html = f"""<!DOCTYPE html>
<html lang="it"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#eef2f7;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background:#eef2f7;padding:24px 12px;">
<tr><td align="center">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
         style="max-width:600px;width:100%;background:#ffffff;border-radius:14px;overflow:hidden;
                font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">
    <tr><td style="background:#1e1b4b;padding:24px 28px;">
      <h1 style="margin:0 0 4px;color:#ffffff;font-size:19px;font-weight:700;">
        Ci sono notizie nuove</h1>
      <p style="margin:0;color:rgba(255,255,255,.75);font-size:13px;">
        Riepilogo delle ultime {dati["ore"]} ore</p>
    </td></tr>

    <tr><td style="padding:22px 28px 6px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="6" border="0"><tr>
        {riquadro(dati["nuove"], "Nuove")}
        {riquadro(dati["da_validare"], "Da validare")}
        {riquadro(dati["alta_rilevanza"], "Alta rilevanza")}
      </tr></table>
    </td></tr>

    <tr><td style="padding:20px 28px 10px;">
      <h2 style="margin:0 0 14px;font-size:15px;color:#0f172a;">Cosa c'è da fare</h2>
      {azioni_html}
    </td></tr>

    <tr><td style="padding:16px 28px 24px;border-top:1px solid #e2e8f0;">
      <p style="margin:0;color:#94a3b8;font-size:11.5px;line-height:1.6;">
        Messaggio automatico di Customer Intelligence Monitor. Arriva solo
        quando la ricerca trova notizie nuove.</p>
    </td></tr>
  </table>
</td></tr></table>
</body></html>"""

    righe = [f"Ci sono notizie nuove - riepilogo delle ultime {dati['ore']} ore", ""]
    righe.append(f"Notizie nuove: {dati['nuove']}")
    righe.append(f"In attesa di validazione: {dati['da_validare']}")
    righe.append(f"Ad alta rilevanza: {dati['alta_rilevanza']}")
    righe.append("")
    righe.append("Cosa c'è da fare:")
    if azioni:
        for a in azioni:
            righe.append(f"- {a['titolo']}: {a['dettaglio']}")
            if base:
                righe.append(f"  {base}{a['link']}")
    else:
        righe.append("- niente in sospeso")

    return {"subject": oggetto, "html": html, "text": "\n".join(righe)}


def invia_se_serve(db: Session, base_url: str = "", ore: int = 24) -> Dict[str, Any]:
    """Prepara e invia il riepilogo, se c'e' qualcosa da dire.

    Restituisce sempre un esito leggibile: chi la chiama (lo scheduler)
    non deve interrompere il giro per un problema di posta.
    """
    from app.services.email_sender import EmailSender

    dati = raccogli(db, base_url=base_url, ore=ore)
    if not vale_la_pena(dati):
        return {"sent": False, "reason": "nessuna notizia nuova", "data": dati}

    destinatario = (settings.SMTP_FROM_EMAIL or "").strip()
    if not destinatario:
        return {"sent": False, "reason": "nessun indirizzo amministratore configurato", "data": dati}

    messaggio = componi(dati)
    sender = EmailSender(db)
    problema = sender.config_problem()
    if problema:
        return {"sent": False, "reason": problema, "data": dati}

    try:
        esito = sender.send_report(
            [destinatario],
            messaggio["subject"],
            messaggio["html"],
            messaggio["text"],
        )
    except Exception as e:
        return {"sent": False, "reason": str(e), "data": dati}

    if not esito.get("success"):
        return {"sent": False, "reason": esito.get("error", "invio fallito"), "data": dati}

    return {"sent": True, "to": destinatario, "subject": messaggio["subject"], "data": dati}
