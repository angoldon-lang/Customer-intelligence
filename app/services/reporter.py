"""Report generation service."""

from datetime import datetime
from html import escape
from typing import List, Dict, Any
from sqlalchemy.orm import Session
from app.models import NewsItem, Report, Cluster


class ReportGenerator:
    """Generate email reports for clusters."""

    def generate_cluster_report(
        self,
        db: Session,
        cluster: Cluster,
        period_start: datetime,
        period_end: datetime,
    ) -> Report:
        """
        Generate report for cluster with news from period.

        Returns:
            Report object (not yet sent)
        """
        # Get news items for cluster companies from period
        from sqlalchemy import and_, func
        from app.models import CompanyCluster

        company_ids = [cc.company_id for cc in cluster.companies]
        if not company_ids:
            news_items = []
        else:
            # Not every provider supplies a publication date. Fall back to
            # created_at for those, otherwise a NULL published_date makes the
            # comparison NULL and the item silently drops out of every report.
            effective_date = func.coalesce(NewsItem.published_date, NewsItem.created_at)
            news_items = db.query(NewsItem).filter(
                and_(
                    NewsItem.company_id.in_(company_ids),
                    effective_date >= period_start,
                    effective_date <= period_end,
                    NewsItem.status.in_(["Approved", "New"]),
                    NewsItem.relevance_score >= cluster.min_relevance_score,
                )
            ).order_by(NewsItem.relevance_score.desc()).all()

        # Generate report content
        from app.services.branding import get_branding
        brand = get_branding(db)

        body_html = self._generate_html_report(cluster, news_items, period_start, period_end, brand)
        body_text = self._generate_text_report(cluster, news_items, period_start, period_end, brand)

        subject = f"{brand['name']} - {cluster.cluster_name} - {period_end.strftime('%Y-%m-%d')}"

        # Create report object
        report = Report(
            cluster_id=cluster.id,
            period_start=period_start,
            period_end=period_end,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            status="Draft",
        )

        db.add(report)
        db.commit()
        db.refresh(report)

        return report

    @staticmethod
    def report_stats(news_items: List[NewsItem]) -> Dict[str, Any]:
        """I numeri del periodo, calcolati dalle notizie che il report porta.

        Niente query in piu': tutto si ricava da quello che e' gia' stato
        selezionato, cosi' le statistiche non possono raccontare un
        periodo diverso da quello elencato sotto.
        """
        per_categoria: Dict[str, int] = {}
        per_azienda: Dict[str, int] = {}
        fonti = set()
        punteggi = []

        for n in news_items:
            categoria = n.category or "Non classificata"
            per_categoria[categoria] = per_categoria.get(categoria, 0) + 1
            if n.company:
                nome = n.company.company_name
                per_azienda[nome] = per_azienda.get(nome, 0) + 1
            if n.source_name:
                fonti.add(n.source_name)
            if n.relevance_score:
                punteggi.append(n.relevance_score)

        return {
            "totale": len(news_items),
            "aziende": len(per_azienda),
            "fonti": len(fonti),
            "alta_rilevanza": sum(1 for p in punteggi if p >= 8),
            "media": round(sum(punteggi) / len(punteggi), 1) if punteggi else 0,
            "categorie": sorted(per_categoria.items(), key=lambda x: -x[1]),
            "top_aziende": sorted(per_azienda.items(), key=lambda x: -x[1])[:5],
        }

    def _generate_html_report(
        self,
        cluster: Cluster,
        news_items: List[NewsItem],
        period_start: datetime,
        period_end: datetime,
        brand: dict = None,
    ) -> str:
        """Il corpo HTML del report.

        Scritto con tabelle e stili in linea, non con un foglio di stile e
        le disposizioni moderne: Outlook e diversi client web buttano via
        il blocco <style> e non conoscono flex o grid, quindi un impianto
        "da pagina web" arriverebbe smontato.
        """
        from app.services.branding import default_branding

        brand = brand or default_branding()
        colore = brand["color"]
        stats = self.report_stats(news_items)
        period_str = f"{period_start.strftime('%d/%m/%Y')} - {period_end.strftime('%d/%m/%Y')}"

        # Riferito per Content-ID, non incorporato: Gmail e Outlook
        # scartano le immagini "data:", e un link al server locale non e'
        # raggiungibile da chi riceve l'email.
        logo_html = (
            f'<img src="cid:{brand["logo_cid"]}" alt="{escape(brand["name"], quote=True)}"'
            f' style="max-height:48px;max-width:220px;display:block;margin-bottom:14px;border:0;">'
            if brand.get("logo_path") else ""
        )

        intro = brand.get("intro") or "Buongiorno,\ndi seguito il riepilogo delle notizie più rilevanti."
        intro_html = "".join(
            f'<p style="margin:0 0 10px;color:#475569;font-size:15px;line-height:1.6;">'
            f'{escape(riga, quote=False)}</p>'
            for riga in intro.splitlines() if riga.strip()
        )

        def riquadro(numero, etichetta) -> str:
            return (
                '<td style="padding:14px 10px;text-align:center;background:#f8fafc;'
                'border:1px solid #e2e8f0;border-radius:10px;" width="25%">'
                f'<div style="font-size:26px;font-weight:700;color:#0f172a;line-height:1.1;">{numero}</div>'
                f'<div style="font-size:11px;color:#64748b;text-transform:uppercase;'
                f'letter-spacing:.04em;margin-top:4px;">{etichetta}</div></td>'
            )

        # Chi nasconde i punteggi non vuole vedere la misura da nessuna
        # parte: al suo posto due numeri che descrivono il periodo senza
        # giudicarlo.
        if brand.get("show_scores"):
            terzo = riquadro(stats["alta_rilevanza"], "Alta rilevanza")
            quarto = riquadro(f'{stats["media"]:g}', "Rilevanza media")
        else:
            terzo = riquadro(len(stats["categorie"]), "Temi")
            quarto = riquadro(stats["fonti"], "Fonti")

        statistiche = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="6" border="0"'
            ' style="margin:0 0 6px;"><tr>'
            + riquadro(stats["totale"], "Notizie")
            + riquadro(stats["aziende"], "Aziende")
            + terzo
            + quarto
            + "</tr></table>"
        )

        # Ripartizione per categoria: la barra e' una cella di tabella con
        # la larghezza in percentuale, l'unico modo che funziona ovunque.
        # Il numero resta sempre scritto accanto: se un client ignora i
        # colori di fondo, l'informazione non si perde.
        categorie_html = ""
        if stats["categorie"]:
            massimo = stats["categorie"][0][1]
            righe = ""
            for nome, quante in stats["categorie"][:6]:
                perc = max(int(quante / massimo * 100), 4)
                righe += f"""
                <tr>
                  <td style="padding:5px 10px 5px 0;font-size:13px;color:#475569;white-space:nowrap;"
                      width="35%">{escape(nome, quote=False)}</td>
                  <td style="padding:5px 0;" width="50%">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                      <tr><td style="background:{colore};height:9px;border-radius:5px;font-size:0;line-height:0;"
                              width="{perc}%">&nbsp;</td>
                          <td style="font-size:0;line-height:0;">&nbsp;</td></tr>
                    </table>
                  </td>
                  <td style="padding:5px 0 5px 10px;font-size:13px;color:#0f172a;font-weight:700;
                             text-align:right;" width="15%">{quante}</td>
                </tr>"""
            categorie_html = f"""
            <h2 style="margin:26px 0 10px;font-size:15px;color:#0f172a;">Di cosa si parla</h2>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{righe}</table>"""

        aziende_html = ""
        if len(stats["top_aziende"]) > 1:
            voci = " &nbsp;·&nbsp; ".join(
                f'{escape(nome, quote=False)} <strong>{quante}</strong>'
                for nome, quante in stats["top_aziende"]
            )
            aziende_html = (
                '<p style="margin:18px 0 0;font-size:13px;color:#64748b;line-height:1.7;">'
                f'<span style="color:#0f172a;font-weight:600;">Più citate:</span> {voci}</p>'
            )

        notizie_html = ""
        if news_items:
            for idx, news in enumerate(news_items, 1):
                link = self.article_link(news)
                published = news.published_date.strftime("%d/%m/%Y") if news.published_date else "—"

                # Titoli e sintesi arrivano da feed di terzi e dal modello:
                # vanno protetti, o un "<" in un titolo rompe il corpo
                # dell'email. quote=False sui testi, cosi' gli apostrofi
                # italiani non diventano &#x27;.
                title = escape(news.title or "", quote=False)
                company = escape(news.company.company_name if news.company else "-", quote=False)
                category = escape(news.category or "", quote=False)
                source = escape(news.source_name or "-", quote=False)
                href = escape(link, quote=True)

                punteggio = news.relevance_score or 0
                tinta = "#dc2626" if punteggio >= 8 else "#d97706" if punteggio >= 6 else "#059669"
                # Il numero resta etichettato: "8/10" da solo, accanto al
                # nome dell'azienda, non dice di cosa sia la misura.
                etichetta = (
                    f'<span style="display:inline-block;padding:2px 8px;border-radius:20px;'
                    f'background:#f1f5f9;color:{tinta};font-size:11px;font-weight:700;">'
                    f'Rilevanza {punteggio:.0f}/10</span>' if brand.get("show_scores") else ""
                )

                # include_why=False sempre: qui sotto "Perche' conta" ha il
                # suo riquadro, e unire le due frasi anche nel corpo
                # stampava la stessa riga due volte di seguito.
                corpo = self.article_text(news, include_why=False)
                corpo_html = (
                    f'<p style="margin:0 0 12px;font-size:14px;line-height:1.6;color:#475569;">'
                    f'{escape(corpo, quote=False)}</p>' if corpo else ""
                )

                # Il classificatore a volte ricopia la sintesi dentro
                # "perche' conta": in quel caso il riquadro ripeterebbe la
                # riga appena letta, e un riquadro che non aggiunge niente
                # insegna a saltarlo anche quando serve.
                perche = ""
                if news.why_it_matters and not self._ripete(news.why_it_matters, corpo):
                    perche = (
                        '<p style="margin:0 0 12px;padding:10px 12px;background:#f8fafc;'
                        'border-radius:8px;font-size:13px;line-height:1.55;color:#475569;">'
                        '<strong style="color:#0f172a;">Perché conta:</strong> '
                        f'{escape(news.why_it_matters, quote=False)}</p>'
                    )

                notizie_html += f"""
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
                       style="margin:0 0 22px;">
                  <tr><td style="border-left:3px solid {colore};padding:0 0 0 16px;">
                    <p style="margin:0 0 6px;font-size:12px;color:#64748b;">
                      <strong style="color:#0f172a;">{company}</strong> &nbsp;{etichetta}
                    </p>
                    <h3 style="margin:0 0 6px;font-size:17px;line-height:1.35;">
                      <a href="{href}" style="color:#0f172a;text-decoration:none;">{idx}. {title}</a>
                    </h3>
                    <p style="margin:0 0 10px;font-size:12px;color:#94a3b8;">
                      {source} &middot; {published}{(' &middot; ' + category) if category else ''}
                    </p>
                    {corpo_html}
                    {perche}
                    <a href="{href}" style="display:inline-block;padding:9px 16px;background:{colore};
                       color:#ffffff;border-radius:8px;font-size:13px;font-weight:600;
                       text-decoration:none;">Leggi l'articolo &rarr;</a>
                  </td></tr>
                </table>"""
        else:
            notizie_html = (
                '<p style="margin:0;padding:24px;text-align:center;background:#f8fafc;'
                'border-radius:10px;color:#64748b;font-size:14px;">'
                'Nessuna notizia rilevante nel periodo considerato.</p>'
            )

        return f"""<!DOCTYPE html>
<html lang="it">
<head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(brand['name'], quote=True)}</title></head>
<body style="margin:0;padding:0;background:#eef2f7;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background:#eef2f7;padding:24px 12px;">
<tr><td align="center">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
         style="max-width:600px;width:100%;background:#ffffff;border-radius:14px;overflow:hidden;
                font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">

    <tr><td style="background:{colore};padding:26px 28px;">
      {logo_html}
      <h1 style="margin:0 0 6px;color:#ffffff;font-size:21px;font-weight:700;">
        {escape(brand['name'], quote=False)}</h1>
      <p style="margin:0;color:rgba(255,255,255,.82);font-size:13px;">
        {escape(cluster.cluster_name, quote=False)} &middot; {period_str}</p>
    </td></tr>

    <tr><td style="padding:24px 28px 8px;">
      {intro_html}
      {statistiche}
      {categorie_html}
      {aziende_html}
    </td></tr>

    <tr><td style="padding:22px 28px 8px;">
      <h2 style="margin:0 0 16px;font-size:15px;color:#0f172a;">
        Le notizie{f' ({stats["totale"]})' if stats['totale'] else ''}</h2>
      {notizie_html}
    </td></tr>

    <tr><td style="padding:18px 28px 26px;border-top:1px solid #e2e8f0;">
      <p style="margin:0;color:#94a3b8;font-size:11.5px;line-height:1.6;">
        {escape(brand['footer'] or '', quote=False)}</p>
    </td></tr>

  </table>
</td></tr></table>
</body></html>"""

    @staticmethod
    def article_link(news: NewsItem) -> str:
        """
        A link the reader can actually open.

        Google News article ids are increasingly opaque blobs that hold no
        publisher URL, and the /rss/ path they sit on serves raw XML
        ("Questo feed non e' disponibile") rather than redirecting. Rows
        saved before this was handled still carry those links, so resolve
        them here too instead of trusting what's stored.
        """
        from app.providers.google_news_rss import GoogleNewsRSSProvider

        return GoogleNewsRSSProvider.normalize_article_url(news.url, news.title)

    @staticmethod
    def _ripete(testo: str, gia_scritto: str) -> bool:
        """Se `testo` non aggiunge niente a quello che si e' gia' letto.

        Il confronto ignora spazi e maiuscole, e tiene conto del taglio a
        320 caratteri del corpo: un troncamento non deve far sembrare
        diverse due frasi identiche.
        """
        a = " ".join((testo or "").split()).lower().rstrip(".… ")
        b = " ".join((gia_scritto or "").split()).lower().rstrip(".… ")
        if not a or not b:
            return False
        b = b.removesuffix("...")
        return a == b or a.startswith(b) or b.startswith(a)

    @staticmethod
    def article_text(news: NewsItem, max_chars: int = 320, include_why: bool = True) -> str:
        """
        The two or three lines that go under the headline.

        Prefers the article's own summary and adds the classifier's reading
        of why it matters - which is the sentence that makes a report worth
        opening. Falls back gracefully: many Google News entries carry no
        usable description at all.

        include_why=False when the caller prints "why it matters" in its own
        block: the HTML report does, and joining them here as well printed
        the same sentence twice, one under the other.
        """
        parts = []
        fonti = (news.summary, news.why_it_matters) if include_why else (news.summary,)
        for value in fonti:
            text = " ".join((value or "").split())
            # Skip the placeholder the fallback classification writes in.
            if not text or text.lower().startswith("classificazione ai"):
                continue
            if text not in parts:
                parts.append(text)

        body = " ".join(parts)
        if len(body) > max_chars:
            body = body[:max_chars].rsplit(" ", 1)[0] + "..."
        return body

    def _generate_text_report(
        self,
        cluster: Cluster,
        news_items: List[NewsItem],
        period_start: datetime,
        period_end: datetime,
        brand: dict = None,
    ) -> str:
        """Generate plain text report content."""
        from app.services.branding import default_branding

        brand = brand or default_branding()
        period_str = f"{period_start.strftime('%d/%m/%Y')} - {period_end.strftime('%d/%m/%Y')}"

        text = f"""CUSTOMER INTELLIGENCE REPORT
================================

Cluster: {cluster.cluster_name}
Periodo: {period_str}

Buongiorno,

di seguito il riepilogo delle notizie più rilevanti relative al cluster {cluster.cluster_name}.

Nel periodo considerato sono state trovate {len(news_items)} notizie che superano il punteggio minimo di rilevanza ({cluster.min_relevance_score}/10).

"""

        if news_items:
            text += "NOTIZIE PRINCIPALI\n" + "=" * 50 + "\n\n"

            for idx, news in enumerate(news_items, 1):
                body = self.article_text(news)
                published = news.published_date.strftime('%d/%m/%Y') if news.published_date else 'N/A'
                company = news.company.company_name if news.company else '-'

                text += f"""{idx}. {news.title}

{company} · {news.source_name} · {published} · {news.category}
"""
                if body:
                    text += f"\n{body}\n"

                # Resolved the same way as the HTML version: the stored URL
                # may still be a Google News /rss/ link that serves XML.
                text += f"""
Leggi l'articolo: {self.article_link(news)}

Punteggi: rilevanza {news.relevance_score:.1f}/10 · urgenza {news.urgency_score:.1f}/10 · opportunità {news.commercial_score:.1f}/10 · rischio {news.risk_score:.1f}/10

"""

        else:
            text += "Nessuna notizia rilevante nel periodo considerato.\n\n"

        text += """
---
Report generato automaticamente da Customer Intelligence Monitor.
Per modifiche alla configurazione dei cluster, contattare l'amministratore.
"""

        return text
