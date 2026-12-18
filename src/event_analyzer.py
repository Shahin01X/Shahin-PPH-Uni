"""Deep Moodle course & document scanner that extracts all dates/events via Gemini."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from google import genai
from playwright.sync_api import sync_playwright

from src.config import Settings
from src.doc_extractor import (
    MAX_DOWNLOAD_BYTES,
    SUPPORTED_EXTENSIONS,
    ExtractedDocument,
    compact_for_event_extraction,
    compute_hash,
    extract_text_from_bytes,
    infer_filename_and_ext,
)
from src.moodle_scraper import (
    MoodleCourse,
    MoodleScraper,
    SessionExpiredError,
    clean_course_name,
    normalize_activity_url,
)
from src.storage import StateStore

logger = logging.getLogger("moodle_briefing.events")

EVENT_EXTRACTION_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-4-carbon",
)

EVENT_SYSTEM_INSTRUCTION = """Du bist ein extrem gründlicher Studien-Assistent an der PPH Augustinum.
Du erhältst sämtliche Inhalte eines einzelnen Moodle-Kurses: Kursseite, Kacheln (Unterabschnitte), Textboxen ([Hinweis]), Textseiten, Foren-Ankündigungen, Aufgaben sowie extrahierte Texte aus hochgeladenen Excel-, PDF-, Word- und PowerPoint-Dateien.

Deine Aufgabe:
Extrahiere ALLE konkreten To-dos, Fristen, Leistungs-/Sondertermine UND informellen Arbeitsaufträge, die man zu Hause erledigen, vorbereiten oder mitbringen muss (Studienjahr 2026/27):
1. Prüfungen, Klausuren, Tests, Oral Exams, Reflexionsgespräche
2. Offizielle Abgaben & Fristen (Moodle-Abgaben, Formulare, Uploads)
3. INFORMELLE ARBEITSAUFTRÄGE & HAUSÜBUNGEN (SEHR WICHTIG!):
   Lies jede Textbox ([Hinweis]), jede Kachel, jede Seite, jedes Forum und jedes Dokument extrem genau!
   Oft schreiben Lehrende Arbeitsaufträge einfach frei in den Text OHNE offiziellen Moodle-Abgabebutton und OHNE konkretes Kalenderdatum – z.B.:
   - „INFOS zur 3. Übungseinheit (virtuell): Suchen Sie sich drei Bilderbücher/Videos aus, erfüllen Sie diese Aufgabenstellungen und bringen Sie diese zur nächsten Übungseinheit mit.“
   - „Workload-Aufgaben im PDF bearbeiten / Lerntagebuch laufend führen / Artikel lesen und Notizen mitbringen / Skizzen vorbereiten.“
   Solche informellen Aufgaben MÜSSEN zwingend als Kategorie `"Arbeitsauftrag"` extrahiert werden – auch wenn kein festes Datum dabeisteht!
4. Präsentationen & Referate
5. Anmeldefristen (z.B. für Veranstaltungen, Gruppen oder Prüfungen)
6. Hospitationen oder verpflichtende Sondertage mit eigener Vorbereitung

EXTREM WICHTIG – STRIKT WEGLASSEN (steht bereits im Stundenplan auf Uniclo):
- KEINE reinen Vorlesungs-, VU-, Seminar-, Übungs- oder Blocktermine OHNE eigene Hausaufgabe/Arbeitsauftrag (z.B. bloß „VO 1 am 15.10.“, „3. Einheit (05.11.)“, „Block 2“)!
  ABER: Wenn bei einer Einheit ein konkreter Arbeitsauftrag / eine virtuelle Aufgabenstellung / etwas Mitbringen-Müssen steht (z.B. „INFOS zur 3. Übungseinheit (virtuell): 3 Bilderbücher aussuchen & Aufgabenstellung erfüllen“), dann EXTRAHIERE diesen Arbeitsauftrag unbedingt!
- KEINE regulären Sprechstunden ohne eigene Hausaufgabe/Abgabe!
- KEINE bereits als „Bereits abgegeben“ markierten Aufgaben!
- KEINE bloßen Literaturlisten, Weblinks oder allgemeinen Modulbeschreibungen ohne konkrete Handlungsaufforderung an Studierende!

Gib AUSSCHLIESSLICH ein gültiges JSON-Array zurück (kein Markdown, kein Text davor oder danach).
Jedes Objekt im Array hat exakt diese Felder:
{
  "title": "Kurzer, klarer Name (Was ist zu erledigen/vorzubereiten? z.B. 'Arbeitsauftrag 3. Übungseinheit (virtuell): 3 Bilderbücher/Videos', 'WORKLOADABGABE', 'Reflexionsgespräche (Gruppe P1c2)')",
  "category": "Prüfung" | "Abgabe" | "Arbeitsauftrag" | "Präsentation" | "Anmeldung" | "Hospitation" | "Termin",
  "date_iso": "YYYY-MM-DD" oder "YYYY-MM-DDTHH:MM" (exaktes Datum für die Sortierung, oder null falls kein konkretes Kalenderdatum angegeben ist),
  "date_label": "Lesbares deutsches Datum (z.B. 'So, 31.01.2027') ODER klare relative Zeitangabe bei Arbeitsaufträgen ohne Datum (z.B. 'Bis zur nächsten Übungseinheit', 'Zur 3. Übungseinheit (virtuell)', 'Laufend im Semester')",
  "time_label": "Uhrzeit falls angegeben, z.B. '09:15 Uhr' oder 'Bis 23:59 Uhr', sonst ''",
  "location": "Raum, Gebäude, Online/Zoom oder Schule falls angegeben, sonst ''",
  "what_i_need": "Konkrete, vollständige Angaben, was genau zu Hause zu erledigen, vorzubereiten oder mitzubringen ist (z.B. wie viele Videos/Bücher, welche Fragen/Aufgabenstellungen, Dateien, Formatvorgaben, Ausdrucke). Falls nichts Spezielles steht: 'Keine besonderen Unterlagen angegeben.'",
  "description": "1–2 kurze, präzise Sätze, worum es geht.",
  "source_name": "Exakter Name der Kachel, Seite oder Datei, in der der Eintrag gefunden wurde",
  "source_url": "Exakte URL der Quelle aus den übergebenen Dokumenten"
}

WEITERE REGELN:
1. IGNORIERE historische Jahreszahlen aus Literaturverzeichnissen, Quellenangaben, Büchern oder Gesetzen (z.B. 1998, 2015, 2022, 2024)!
2. Wenn ein Datum nur als Tag.Monat ohne Jahr steht (z.B. '18.12.' oder '20.01.'), ergänze sinnvoll das Studienjahr (Okt–Dez = 2026, Jan–Jul = 2027).
3. Fasse doppelte Erwähnungen desselben Termins/Auftrags aus mehreren Dateien zu EINEM sauberen Eintrag zusammen und kombiniere dabei alle Hinweise bei `what_i_need`!
4. Erfinde NIEMALS Termine, Aufgaben, Uhrzeiten oder Materialien, die nicht in den Quellen stehen.
5. Wenn in diesem Kurs nur reguläre Vorlesungen und keine eigenen Aufgaben/Arbeitsaufträge/Prüfungen/Sondertermine vorkommen, gib exakt `[]` zurück.
"""

REGULAR_CLASS_RE = re.compile(
    r"(?:^\s*(?:vo|vu|se|ue|ps|lv)\b|^\s*\d+\.\s*(?:einheit|lv|termin)\b|"
    r"\bblock\s*\d+\b|\bsprechstunde\b|\bnachbereitung\b)",
    re.IGNORECASE,
)
ACTION_KEEP_RE = re.compile(
    r"(?:prüfung|pruefung|klausur|exam|test|quiz|abgabe|frist|präsentation|praesentation|"
    r"referat|reflexionsgespräch|reflexionsgespraech|anmeldung|hospitation|abzugeben|einreichen|"
    r"arbeitsauftrag|auftrag|aufgabe|workload|hausübung|hausuebung|mitbringen|vorbereit|"
    r"lerntagebuch|portfolio|aussuchen|erfüll|erfuell|virtuell)",
    re.IGNORECASE,
)


def is_regular_lecture_event(title: str, category: str) -> bool:
    """Return True if an event looks like a routine timetable lecture/VO/VU/SE/Block."""
    cat_low = (category or "").strip().lower()
    if cat_low == "arbeitsauftrag":
        return False
    if cat_low in {"einheit/lv", "vorlesung", "seminar", "vu", "vo"}:
        return not bool(ACTION_KEEP_RE.search(title or ""))
    if REGULAR_CLASS_RE.search(title or "") and not ACTION_KEEP_RE.search(title or ""):
        return True
    return False


def _clean(text: str) -> str:
    return " ".join(text.split()).strip()


def _extract_id(url: str, key: str = "id") -> str:
    vals = parse_qs(urlparse(url).query).get(key)
    return vals[0] if vals else ""


def _build_requests_session(settings: Settings) -> tuple[requests.Session, list[MoodleCourse]]:
    """Authenticate via Playwright (reusing session cookies / auto-login), then return a fast requests.Session."""
    scraper = MoodleScraper(settings)
    with sync_playwright() as p:
        context = scraper._launch_context(p, headless=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(
                f"{settings.moodle_base_url}/my/",
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            page.wait_for_timeout(1200)
            if not scraper._is_logged_in(page):
                creds = scraper._get_auto_login_credentials()
                if creds:
                    ok, msg = scraper._submit_login_form(page, context, creds[0], creds[1])
                    if not ok:
                        raise SessionExpiredError(f"Auto-Login fehlgeschlagen: {msg}")
                else:
                    raise SessionExpiredError(
                        "Bitte Session neu anmelden, um die Kursdokumente zu analysieren."
                    )
            courses = scraper._fetch_courses(page)
            scraper._save_cookies(context)
            pw_cookies = context.cookies()
        finally:
            context.close()

    sess = requests.Session()
    sess.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
        }
    )
    for c in pw_cookies:
        sess.cookies.set(
            c["name"],
            c["value"],
            domain=c.get("domain", ""),
            path=c.get("path", "/"),
        )
    return sess, courses


def _safe_get(sess: requests.Session, url: str, timeout: int = 20) -> requests.Response | None:
    try:
        resp = sess.get(url, timeout=timeout, allow_redirects=True, stream=True)
        if resp.status_code != 200:
            resp.close()
            return None
        content_len = resp.headers.get("Content-Length")
        if content_len and content_len.isdigit() and int(content_len) > MAX_DOWNLOAD_BYTES:
            logger.debug("Überspringe sehr große Datei (%s Bytes): %s", content_len, url)
            resp.close()
            return None
        return resp
    except Exception as exc:
        logger.debug("HTTP-Abruf fehlgeschlagen (%s): %s", url, exc)
        return None


def _read_bounded(resp: requests.Response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                return b""
            chunks.append(chunk)
    finally:
        resp.close()
    return b"".join(chunks)


def _extract_clean_label_text(act_tag: Any) -> str:
    """Extract readable text from an inline Moodle label/textbox without UI button chrome."""
    clone = BeautifulSoup(str(act_tag), "html.parser")
    for noise in clone.select(
        ".accesshide, .sr-only, .activity-information, .automatic-completion-conditions, "
        ".activity-actions, .activity-basis .activity-icon, button, input, script, style"
    ):
        noise.decompose()
    txt = _clean(clone.get_text(" ", strip=True))
    # Strip leftover Moodle 4.x manual-completion text if any
    txt = re.sub(r"\bAls erledigt kennzeichnen\b", "", txt, flags=re.IGNORECASE).strip()
    return _clean(txt)


def _extract_sections_from_soup(
    soup: BeautifulSoup,
    base_url: str,
    seen_urls: set[str],
    fallback_section_name: str = "",
) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Parse all Moodle sections, inline labels, and activity links from a course or tile HTML page."""
    course_lines: list[str] = []
    resource_links: list[tuple[str, str, str]] = []  # (modtype, title, url)

    sections = soup.select("li.section.main, section.course-section, .course-content .section")
    if not sections:
        main_region = soup.select_one("#region-main") or soup
        sections = [main_region]

    seen_act_ids: set[str] = set()

    for sec in sections:
        sec_title_el = sec.select_one(".sectionname, h3.section-title, h2, h3")
        sec_title = _clean(sec_title_el.get_text(" ", strip=True)) if sec_title_el else fallback_section_name
        if sec_title:
            course_lines.append(f"\n=== Abschnitt: {sec_title} ===")

        summary_el = sec.select_one(".summary, .course-description-item, .section-summary-activities")
        if summary_el:
            stxt = _clean(summary_el.get_text(" ", strip=True))
            if stxt:
                course_lines.append(stxt)

        for act in sec.select("li.activity, .activity-wrapper"):
            act_id = (act.get("id") or act.get("data-id") or "").strip()
            if act_id:
                if act_id in seen_act_ids:
                    continue
                seen_act_ids.add(act_id)

            classes = act.get("class") or []
            modtype = ""
            for cls in classes:
                if cls.startswith("modtype_"):
                    modtype = cls.replace("modtype_", "").strip()
                    break

            link_el = act.select_one("a.aalink, .activityname a, a[href*='/mod/']")
            href = link_el.get("href") if link_el else ""
            full_url = urljoin(base_url, href) if href else ""
            if not modtype and "/mod/" in full_url:
                m = re.search(r"/mod/([a-z0-9_]+)/", full_url)
                if m:
                    modtype = m.group(1)

            # Inline labels & textboxes often contain informal assignments, exam dates & material lists!
            if modtype == "label" or not full_url:
                lbl_txt = _extract_clean_label_text(act)
                if len(lbl_txt) >= 8:
                    course_lines.append(f"[Hinweis] {lbl_txt}")
                # Check if label embeds direct pluginfile links (PDF/Excel/Word)
                for pl in act.select("a[href*='pluginfile.php']"):
                    p_url = urljoin(base_url, pl.get("href") or "")
                    p_title = _clean(pl.get_text(" ", strip=True)) or "Angehängte Datei"
                    if p_url not in seen_urls:
                        seen_urls.add(p_url)
                        resource_links.append(("pluginfile", p_title, p_url))
                continue

            title_el = act.select_one(".instancename") or link_el
            title_clone = BeautifulSoup(str(title_el), "html.parser")
            for sr in title_clone.select(".accesshide, .sr-only"):
                sr.decompose()
            title = _clean(title_clone.get_text(" ", strip=True))

            # Capture inline dates & descriptions shown directly beneath activities on the course page
            act_dates = act.select_one(".activity-dates, [data-region='activity-dates']")
            act_desc = act.select_one(".contentafterlink, .activity-altcontent, .activity-description")
            extra_bits = []
            if act_dates:
                extra_bits.append(_clean(act_dates.get_text(" ", strip=True)))
            if act_desc:
                desc_txt = _extract_clean_label_text(act_desc)
                if desc_txt:
                    extra_bits.append(desc_txt)
            if title:
                line = f"- {title} ({modtype})"
                if extra_bits:
                    line += " | " + " | ".join(extra_bits)
                course_lines.append(line)

            if full_url and full_url not in seen_urls:
                seen_urls.add(full_url)
                if modtype in {"resource", "folder", "page", "assign", "quiz", "forum", "book"}:
                    resource_links.append((modtype, title or modtype, full_url))

    return course_lines, resource_links


def _crawl_course_documents(
    sess: requests.Session,
    base_url: str,
    course: MoodleCourse,
    max_files_per_course: int = 35,
) -> list[ExtractedDocument]:
    """Download and extract text from ALL course page text, hidden tiles, labels, pages, books, folders, PDFs, Excel, Word, PPTX & forums."""
    docs: list[ExtractedDocument] = []
    seen_urls: set[str] = set()

    resp = _safe_get(sess, course.url, timeout=25)
    if not resp:
        return docs
    html = _read_bounded(resp).decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")

    # 1) Main course page structure: section titles, summaries, inline labels & activity intros
    course_lines, resource_links = _extract_sections_from_soup(soup, base_url, seen_urls)
    course_page_text = "\n".join(course_lines).strip()
    if course_page_text:
        docs.append(
            ExtractedDocument(
                source_key=f"course_page:{course.course_id}",
                course_id=course.course_id,
                course_name=course.name,
                title="Kursseite (Übersicht & Hinweise)",
                filename="kursseite.html",
                doc_type="course_page",
                url=course.url,
                text=course_page_text,
                content_hash=compute_hash(course_page_text),
            )
        )

    # 1b) Hidden tiles/sections in format-tiles or format-grid courses (e.g. Erfahrungsfeld Farbe, Sachunterricht)
    hidden_tiles = MoodleScraper._discover_hidden_tile_urls(soup, course.course_id, base_url)
    if hidden_tiles:
        logger.info(
            "Tiefen-Scan '%s': %d versteckte Kacheln gefunden – lade alle Kacheln...",
            course.name,
            len(hidden_tiles),
        )
        for tile_idx, (tile_title, tile_url) in enumerate(hidden_tiles, start=1):
            tr = _safe_get(sess, tile_url, timeout=20)
            if not tr:
                continue
            thtml = _read_bounded(tr).decode("utf-8", errors="replace")
            tsoup = BeautifulSoup(thtml, "html.parser")
            t_lines, t_links = _extract_sections_from_soup(
                tsoup, base_url, seen_urls, fallback_section_name=tile_title
            )
            resource_links.extend(t_links)
            tile_text = "\n".join(t_lines).strip()
            if tile_text:
                sec_id = _extract_id(tile_url, "id") or _extract_id(tile_url, "section") or str(tile_idx)
                docs.append(
                    ExtractedDocument(
                        source_key=f"course_tile:{course.course_id}:{sec_id}",
                        course_id=course.course_id,
                        course_name=course.name,
                        title=f"Kachel: {tile_title}",
                        filename=f"kachel_{sec_id}.html",
                        doc_type="course_page",
                        url=tile_url,
                        text=tile_text,
                        content_hash=compute_hash(tile_text),
                    )
                )

    # Expand folders & collect all downloadable files + pages + assignments + forums
    download_queue: list[tuple[str, str, str]] = []  # (kind, title, url)

    for modtype, title, url in resource_links:
        if modtype == "page":
            r = _safe_get(sess, url)
            if r:
                psoup = BeautifulSoup(_read_bounded(r).decode("utf-8", errors="replace"), "html.parser")
                main_el = psoup.select_one("#region-main .generalbox, #region-main [role='main'], #region-main")
                ptxt = _clean(main_el.get_text("\n", strip=True)) if main_el else ""
                if ptxt:
                    docs.append(
                        ExtractedDocument(
                            source_key=f"page:{course.course_id}:{_extract_id(url) or compute_hash(url)}",
                            course_id=course.course_id,
                            course_name=course.name,
                            title=title,
                            filename=f"{title}.html",
                            doc_type="page",
                            url=url,
                            text=ptxt,
                            content_hash=compute_hash(ptxt),
                        )
                    )
                for pl in psoup.select("#region-main a[href*='pluginfile.php']"):
                    p_url = urljoin(base_url, pl.get("href") or "")
                    p_name = _clean(pl.get_text(" ", strip=True)) or title
                    if p_url not in seen_urls:
                        seen_urls.add(p_url)
                        download_queue.append(("pluginfile", p_name, p_url))

        elif modtype in {"assign", "quiz"}:
            norm_url = normalize_activity_url(url)
            r = _safe_get(sess, norm_url)
            if r:
                asoup = BeautifulSoup(_read_bounded(r).decode("utf-8", errors="replace"), "html.parser")
                parts = []
                dates_el = asoup.select_one(".activity-dates, [data-region='activity-dates']")
                if dates_el:
                    parts.append(_clean(dates_el.get_text(" ", strip=True)))
                intro_el = asoup.select_one(".activity-description, #intro, .mod_introbox")
                if intro_el:
                    parts.append(_clean(intro_el.get_text(" ", strip=True)))
                status_el = asoup.select_one("td.submissionstatussubmitted, .submissionstatussubmitted")
                if status_el:
                    parts.append("Status: Bereits abgegeben")
                atxt = "\n".join(p for p in parts if p)
                if atxt:
                    docs.append(
                        ExtractedDocument(
                            source_key=f"assign:{course.course_id}:{_extract_id(norm_url) or compute_hash(norm_url)}",
                            course_id=course.course_id,
                            course_name=course.name,
                            title=title,
                            filename=title,
                            doc_type="assign",
                            url=norm_url,
                            text=atxt,
                            content_hash=compute_hash(atxt),
                        )
                    )
                for pl in asoup.select("a[href*='introattachment'], #intro a[href*='pluginfile.php']"):
                    p_url = urljoin(base_url, pl.get("href") or "")
                    p_name = _clean(pl.get_text(" ", strip=True)) or title
                    if p_url not in seen_urls:
                        seen_urls.add(p_url)
                        download_queue.append(("pluginfile", p_name, p_url))

        elif modtype == "folder":
            r = _safe_get(sess, url)
            if r:
                fsoup = BeautifulSoup(_read_bounded(r).decode("utf-8", errors="replace"), "html.parser")
                f_intro = fsoup.select_one(".activity-description, #intro, .mod_introbox")
                if f_intro:
                    ftxt = _clean(f_intro.get_text(" ", strip=True))
                    if ftxt:
                        docs.append(
                            ExtractedDocument(
                                source_key=f"folder_intro:{course.course_id}:{_extract_id(url) or compute_hash(url)}",
                                course_id=course.course_id,
                                course_name=course.name,
                                title=f"Ordner: {title}",
                                filename=title,
                                doc_type="page",
                                url=url,
                                text=ftxt,
                                content_hash=compute_hash(ftxt),
                            )
                        )
                for pl in fsoup.select(".foldertree a[href*='pluginfile.php'], #region-main a[href*='pluginfile.php']"):
                    p_url = urljoin(base_url, pl.get("href") or "")
                    p_name = _clean(pl.get_text(" ", strip=True)) or title
                    if p_url not in seen_urls:
                        seen_urls.add(p_url)
                        download_queue.append(("pluginfile", f"{title} / {p_name}", p_url))

        elif modtype == "forum":
            # Prioritize announcement/news forums or any forum with recent posts
            r = _safe_get(sess, url)
            if r:
                fsoup = BeautifulSoup(_read_bounded(r).decode("utf-8", errors="replace"), "html.parser")
                forum_posts: list[str] = []
                for row in fsoup.select("table.discussion-list tbody tr.discussion, table.forumheaderlist tbody tr")[:6]:
                    tlink = row.select_one("a[href*='discuss.php']")
                    if not tlink:
                        continue
                    d_url = urljoin(base_url, tlink.get("href") or "")
                    d_title = _clean(tlink.get_text(" ", strip=True))
                    dr = _safe_get(sess, d_url, timeout=15)
                    if dr:
                        dsoup = BeautifulSoup(_read_bounded(dr).decode("utf-8", errors="replace"), "html.parser")
                        content = dsoup.select_one(".post-content-container, .posting.fullpost, .forumpost .content")
                        snippet = _clean(content.get_text(" ", strip=True))[:900] if content else ""
                        forum_posts.append(f"Thema: {d_title}\n{snippet}")
                        for pl in dsoup.select(".forumpost a[href*='pluginfile.php']"):
                            p_url = urljoin(base_url, pl.get("href") or "")
                            p_name = _clean(pl.get_text(" ", strip=True)) or d_title
                            if p_url not in seen_urls:
                                seen_urls.add(p_url)
                                download_queue.append(("pluginfile", p_name, p_url))
                if forum_posts:
                    ftext = "\n\n---\n\n".join(forum_posts)
                    docs.append(
                        ExtractedDocument(
                            source_key=f"forum:{course.course_id}:{_extract_id(url) or compute_hash(url)}",
                            course_id=course.course_id,
                            course_name=course.name,
                            title=f"Forum: {title}",
                            filename=title,
                            doc_type="forum",
                            url=url,
                            text=ftext,
                            content_hash=compute_hash(ftext),
                        )
                    )

        elif modtype == "book":
            r = _safe_get(sess, url)
            if r:
                bsoup = BeautifulSoup(_read_bounded(r).decode("utf-8", errors="replace"), "html.parser")
                book_parts: list[str] = []
                main_el = bsoup.select_one("#region-main .book_content, #region-main .generalbox, #region-main")
                if main_el:
                    btxt = _clean(main_el.get_text("\n", strip=True))
                    if btxt:
                        book_parts.append(btxt)
                chapter_links: list[str] = []
                for ch_a in bsoup.select(".book_toc_numbered a[href*='chapterid='], .book_toc_bullets a[href*='chapterid='], a[href*='mod/book/view.php'][href*='chapterid=']"):
                    ch_url = urljoin(base_url, ch_a.get("href") or "")
                    if ch_url and ch_url not in chapter_links and ch_url != url:
                        chapter_links.append(ch_url)
                for ch_url in chapter_links[:8]:
                    cr = _safe_get(sess, ch_url, timeout=15)
                    if cr:
                        csoup = BeautifulSoup(_read_bounded(cr).decode("utf-8", errors="replace"), "html.parser")
                        c_el = csoup.select_one("#region-main .book_content, #region-main .generalbox")
                        if c_el:
                            ctxt = _clean(c_el.get_text("\n", strip=True))
                            if ctxt:
                                book_parts.append(ctxt)
                full_book = "\n\n---\n\n".join(book_parts)
                if full_book:
                    docs.append(
                        ExtractedDocument(
                            source_key=f"book:{course.course_id}:{_extract_id(url) or compute_hash(url)}",
                            course_id=course.course_id,
                            course_name=course.name,
                            title=f"Buch: {title}",
                            filename=f"{title}.html",
                            doc_type="page",
                            url=url,
                            text=full_book,
                            content_hash=compute_hash(full_book),
                        )
                    )

        elif modtype in {"resource", "pluginfile"}:
            download_queue.append((modtype, title, url))

    # Prioritize schedule-looking files first (Termin, Plan, Syllabus, Excel, Org, 1. Einheit)
    priority_re = re.compile(
        r"(?:\.xlsx?|\.docx|\.pptx|termin|plan|syllabus|kalender|prüfung|klausur|übersicht|uebersicht|organis|workload|einheit\s*1|1\.\s*einheit|1\.\s*lv|ablauf|gruppe|hospitation|abgabe)",
        re.IGNORECASE,
    )
    download_queue.sort(key=lambda item: (0 if priority_re.search(item[1] + " " + item[2]) else 1))

    # Download and parse files
    parsed_files = 0
    for kind, title, url in download_queue:
        if parsed_files >= max_files_per_course:
            break
        fetch_url = f"{url}&redirect=1" if (kind == "resource" and "redirect=" not in url) else url
        r = _safe_get(sess, fetch_url, timeout=20)
        if not r:
            continue

        final_url = r.url
        cd = r.headers.get("Content-Disposition", "")
        ct = r.headers.get("Content-Type", "")
        filename, ext = infer_filename_and_ext(final_url, cd, ct)

        # If mod/resource returned an HTML wrapper page containing a pluginfile link, follow it
        if ext in {".html", ".htm"} and "mod/resource/view.php" in final_url:
            wrapper_html = _read_bounded(r).decode("utf-8", errors="replace")
            wsoup = BeautifulSoup(wrapper_html, "html.parser")
            inner = wsoup.select_one("a[href*='pluginfile.php'], object[data*='pluginfile.php'], iframe[src*='pluginfile.php']")
            if inner:
                inner_href = inner.get("href") or inner.get("data") or inner.get("src") or ""
                inner_url = urljoin(base_url, inner_href)
                r2 = _safe_get(sess, inner_url, timeout=20)
                if not r2:
                    continue
                r = r2
                final_url = r.url
                cd = r.headers.get("Content-Disposition", "")
                ct = r.headers.get("Content-Type", "")
                filename, ext = infer_filename_and_ext(final_url, cd, ct)
            else:
                continue

        if ext not in SUPPORTED_EXTENSIONS or ext in {".html", ".htm"}:
            r.close()
            continue

        raw_bytes = _read_bounded(r)
        if not raw_bytes:
            continue

        extracted, doc_type = extract_text_from_bytes(raw_bytes, ext)
        if not extracted.strip():
            continue

        parsed_files += 1
        src_key = f"file:{course.course_id}:{_extract_id(url) or compute_hash(final_url)}"
        docs.append(
            ExtractedDocument(
                source_key=src_key,
                course_id=course.course_id,
                course_name=course.name,
                title=title or filename,
                filename=filename,
                doc_type=doc_type,
                url=url,
                text=extracted,
                content_hash=compute_hash(extracted),
            )
        )

    return docs


def _parse_json_array(raw_text: str) -> list[dict[str, Any]]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        return []
    try:
        parsed = json.loads(text[start : end + 1])
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


DOC_TYPE_PRIORITY: dict[str, int] = {
    "course_page": 0,
    "assign": 1,
    "page": 2,
    "excel": 3,
    "forum": 4,
    "word": 5,
    "pptx": 6,
    "text": 7,
    "pdf": 8,
}


def _extract_events_with_gemini(
    client: genai.Client,
    course: MoodleCourse,
    docs: list[ExtractedDocument],
    now: datetime,
) -> tuple[list[dict[str, Any]], bool]:
    """Send compacted course documents to Gemini in one call and return (events, succeeded)."""
    # Sort so schedules (course page, assignments, pages, Excel, forums, Word, PPTX) always come before big PDFs
    ordered_docs = sorted(
        docs,
        key=lambda d: (DOC_TYPE_PRIORITY.get(d.doc_type, 9), len(d.text)),
    )

    packed_docs: list[dict[str, str]] = []
    total_chars = 0
    default_doc_cap = 3400 if len(ordered_docs) <= 10 else 2400
    max_total_chars = 32_000

    for doc in ordered_docs:
        # Never prematurely cut inline course pages/tiles, assignments, pages, or forums
        if doc.doc_type == "course_page":
            doc_cap = 9000
        elif doc.doc_type in {"assign", "page", "forum"}:
            doc_cap = 4500
        else:
            doc_cap = default_doc_cap
        compact = compact_for_event_extraction(doc.text, max_chars=doc_cap)
        if not compact.strip():
            continue
        if total_chars + len(compact) > max_total_chars:
            remaining = max_total_chars - total_chars
            if remaining < 500:
                break
            compact = compact[:remaining]
        packed_docs.append(
            {
                "quelle_name": f"{doc.title} ({doc.filename})" if doc.filename and doc.filename != doc.title else doc.title,
                "typ": doc.doc_type,
                "url": doc.url,
                "inhalt": compact,
            }
        )
        total_chars += len(compact)

    if not packed_docs:
        return [], True

    prompt = (
        f"Heutiges Datum: {now.strftime('%d.%m.%Y')} (Studienjahr 2026/27).\n"
        f"Fach: {course.name}\n"
        f"Anzahl analysierter Quellen in diesem Kurs: {len(packed_docs)}\n\n"
        "Extrahiere alle Termine, Fristen, Prüfungen, Präsentationen UND informellen Arbeitsaufträge / Hausübungen "
        "(auch aus Textboxen [Hinweis], Kacheln oder Dokumenten ohne konkretes Kalenderdatum!) als JSON-Array:\n\n"
        + json.dumps(packed_docs, ensure_ascii=False, indent=1)
    )

    raw_response = ""
    for model_name in EVENT_EXTRACTION_MODELS:
        try:
            result_box: dict[str, Any] = {}

            def _invoke(m: str = model_name) -> None:
                try:
                    result_box["interaction"] = client.interactions.create(
                        model=m,
                        input=prompt,
                        system_instruction=EVENT_SYSTEM_INSTRUCTION,
                        generation_config={"temperature": 0.1},
                        store=False,
                        timeout=35.0,
                    )
                except Exception as exc:
                    result_box["error"] = exc

            worker = threading.Thread(target=_invoke, daemon=True)
            worker.start()
            worker.join(timeout=40.0)
            if worker.is_alive():
                raise TimeoutError(f"Timeout (>40s) bei {model_name}")
            if "error" in result_box:
                raise result_box["error"]

            text = (result_box["interaction"].output_text or "").strip()
            if text:
                raw_response = text
                break
        except Exception as exc:
            err_str = str(exc).lower()
            logger.warning("Termin-Analyse für '%s' mit %s fehlgeschlagen: %s", course.name, model_name, exc)
            if any(tok in err_str for tok in ("api_key_invalid", "invalid api key", "401", "403")):
                raise
            time.sleep(2.0)

    if not raw_response:
        return [], False

    raw_events = _parse_json_array(raw_response)
    normalized: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    valid_categories = {
        "Prüfung",
        "Abgabe",
        "Arbeitsauftrag",
        "Präsentation",
        "Anmeldung",
        "Hospitation",
        "Termin",
    }

    for ev in raw_events:
        title = _clean(str(ev.get("title") or ""))
        raw_cat = str(ev.get("category") or "Termin").strip()
        date_label = _clean(str(ev.get("date_label") or ""))
        if not title:
            continue
        if not date_label:
            if raw_cat.lower() in {"arbeitsauftrag", "abgabe"}:
                date_label = "Ohne festes Datum / Laufend"
            else:
                continue

        if is_regular_lecture_event(title, raw_cat):
            continue

        date_iso_raw = ev.get("date_iso")
        date_iso = str(date_iso_raw).strip() if date_iso_raw else None
        if date_iso and not re.match(r"^202[6-8]-\d{2}-\d{2}", date_iso):
            if re.match(r"^\d{4}-", date_iso):
                continue
            date_iso = None

        category = raw_cat if raw_cat in valid_categories else "Termin"

        sig = f"{course.course_id}|{title.lower()[:50]}|{date_iso or date_label.lower()}"
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        event_key = "ev:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
        normalized.append(
            {
                "event_key": event_key,
                "course_id": course.course_id,
                "course_name": clean_course_name(course.name),
                "title": title,
                "category": category,
                "date_iso": date_iso,
                "date_label": date_label,
                "time_label": _clean(str(ev.get("time_label") or "")),
                "location": _clean(str(ev.get("location") or "")),
                "what_i_need": _clean(str(ev.get("what_i_need") or "")) or "Keine besonderen Unterlagen angegeben.",
                "description": _clean(str(ev.get("description") or "")),
                "source_name": _clean(str(ev.get("source_name") or "Moodle-Kurs")),
                "source_url": str(ev.get("source_url") or course.url).strip() or course.url,
            }
        )

    return normalized, True


def _merge_official_tasks(
    course: MoodleCourse,
    events: list[dict[str, Any]],
    store: StateStore,
) -> list[dict[str, Any]]:
    """Ensure open official Moodle assignments appear in Termine and already-submitted ones are removed."""
    dash = store.get_dashboard_data()
    submitted_titles = [
        (t.get("title") or "").strip().lower()
        for t in dash.get("tasks", [])
        if t.get("course_id") == course.course_id
        and (t.get("status") or "").strip().lower() == "abgegeben"
    ]
    # Drop any Gemini-extracted event that corresponds to an already submitted Moodle assignment
    merged: list[dict[str, Any]] = []
    for ev in events:
        ev_title_low = ev["title"].lower()
        if any(st and (st in ev_title_low or ev_title_low in st) for st in submitted_titles):
            continue
        merged.append(ev)

    existing_keys = {
        (ev.get("date_iso") or "")[:10] + "|" + ev["title"].lower()[:25]
        for ev in merged
    }
    for t in dash.get("tasks", []):
        if t.get("course_id") != course.course_id:
            continue
        if (t.get("status") or "").strip().lower() == "abgegeben":
            continue
        due_iso = (t.get("due_at") or "")[:16] or None
        sig = ((due_iso or "")[:10]) + "|" + (t.get("title") or "").lower()[:25]
        # Skip if Gemini already extracted an event on the exact same date with overlapping title
        if any(
            (ev.get("date_iso") or "")[:10] == (due_iso or "")[:10]
            and (
                t["title"].lower()[:15] in ev["title"].lower()
                or ev["title"].lower()[:15] in t["title"].lower()
            )
            for ev in merged
            if due_iso
        ):
            continue
        if sig in existing_keys:
            continue
        existing_keys.add(sig)
        what_need = (t.get("ai_summary") or t.get("description") or "").strip()
        if what_need:
            what_need = re.sub(r"[*_#]+", "", what_need).replace("\n", " ")[:280]
        else:
            what_need = "Siehe Aufgabenbeschreibung direkt in Moodle."
        ev_key = "ev:" + hashlib.sha256(f"task|{t['task_key']}".encode("utf-8")).hexdigest()[:16]
        merged.append(
            {
                "event_key": ev_key,
                "course_id": course.course_id,
                "course_name": clean_course_name(course.name),
                "title": t["title"],
                "category": "Abgabe",
                "date_iso": due_iso,
                "date_label": t.get("due_label") or (due_iso or "Offen"),
                "time_label": (due_iso[11:16] + " Uhr") if (due_iso and len(due_iso) >= 16) else "",
                "location": "Moodle-Abgabe",
                "what_i_need": what_need,
                "description": f"Offizielle Moodle-Abgabe ({t.get('activity_type', 'Aufgabe')}) – Status: {t.get('status', 'Offen')}.",
                "source_name": f"Moodle-Aufgabe: {t['title']}",
                "source_url": t.get("url") or course.url,
            }
        )
    return merged


def run_deep_event_scan(
    settings: Settings,
    force: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Deep-scan ALL active Moodle courses, documents (Excel/PDF/Word/PPTX), pages & forums for events."""
    settings.validate_for_ai()
    now = datetime.now(settings.tz)
    store = StateStore(settings.db_path)
    client = genai.Client(api_key=settings.gemini_api_key)

    def notify(msg: str) -> None:
        logger.info(msg)
        if progress_cb:
            progress_cb(msg)

    notify("Verbinde mit Moodle für Tiefenanalyse aller Kurse & Dateien...")
    sess, courses = _build_requests_session(settings)

    total_docs_scanned = 0
    total_courses_analyzed = 0
    total_courses_cached = 0

    try:
        for idx, course in enumerate(courses, start=1):
            notify(f"Tiefen-Scan Kurs {idx}/{len(courses)}: {course.name} (lade Seiten & Dateien)...")
            docs = _crawl_course_documents(sess, settings.moodle_base_url, course)
            total_docs_scanned += len(docs)

            cached_hashes = store.get_analyzed_hashes(course.course_id)
            needs_analysis = force or not docs or any(
                cached_hashes.get(d.source_key) != d.content_hash for d in docs
            )

            if not needs_analysis:
                total_courses_cached += 1
                logger.info(
                    "Kurs '%s' unverändert (%d Quellen im Cache) – übersprungen.",
                    course.name,
                    len(docs),
                )
                continue

            notify(
                f"KI analysiert Kurs {idx}/{len(courses)}: {course.name} "
                f"({len(docs)} Quellen inkl. Dateien)..."
            )
            events, succeeded = _extract_events_with_gemini(client, course, docs, now)
            events = _merge_official_tasks(course, events, store)
            src_records = (
                [
                    {
                        "source_key": d.source_key,
                        "content_hash": d.content_hash,
                        "doc_type": d.doc_type,
                        "title": d.title,
                        "url": d.url,
                    }
                    for d in docs
                ]
                if succeeded
                else []
            )
            store.replace_course_events(
                course_id=course.course_id,
                events=events,
                sources=src_records,
                updated_at=now.isoformat(),
            )
            if succeeded:
                total_courses_analyzed += 1
            logger.info(
                "Kurs '%s': %d Termine aus %d Quellen extrahiert (KI ok=%s).",
                course.name,
                len(events),
                len(docs),
                succeeded,
            )
            # Gentle pacing to stay cleanly inside Gemini Free-Tier rate limits
            time.sleep(2.0)
    finally:
        sess.close()

    all_events = store.get_events()
    summary = {
        "courses": len(courses),
        "courses_analyzed": total_courses_analyzed,
        "courses_cached": total_courses_cached,
        "docs_scanned": total_docs_scanned,
        "total_events": len(all_events),
    }
    notify(
        f"Tiefen-Scan abgeschlossen! {summary['total_events']} Termine aus "
        f"{summary['docs_scanned']} Quellen in {summary['courses']} Kursen gefunden."
    )
    return summary
