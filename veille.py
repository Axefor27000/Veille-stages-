#!/usr/bin/env python3
"""Veille des stages de récupération de points (Eure).

Lit plusieurs pages publiques, compare avec l'état précédent, journalise les
événements (création, suppression, prix, statut, places) dans le dépôt de
données, et envoie des notifications ntfy.

Variables d'environnement :
  NTFY_TOPIC   nom du canal ntfy (secret)
  DATA_DIR     dossier du dépôt de données (défaut : data)
  NOTIFY_OWN   "1" pour être aussi notifié des changements sur vos propres stages
"""
import csv
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

TZ = ZoneInfo("Europe/Paris")
DATA = os.environ.get("DATA_DIR", "data")
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NOTIFY_OWN = os.environ.get("NOTIFY_OWN", "0") == "1"
OWN_AGREMENT = "R2102700010"  # Axéfor
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

AGREMENTS = {
    "R2102700010": "Axéfor",
    "R1502700050": "Points De Vue",
    "R1502700010": "Point Permis Prevention",
    "R1302700120": "Automobile Club Association",
    "R1702700040": "Blanchard",
    "R1902700010": "Anper",
    "R1302700060": "ActiROUTE",
}

PDV = "https://www.stage-pointsdevue.fr/index.php?option=com_eventbooking&view=search&layout=table&filter_city={}&Itemid=181"

SOURCES = [
    {"id": "srp-eure", "label": "stage-recuperation-points.com",
     "url": "https://www.stage-recuperation-points.com/stage-eure-27/", "parser": "srp"},
    {"id": "pdv-louviers", "label": "Points De Vue (Louviers)",
     "url": PDV.format("Louviers"), "parser": "pdv", "agrement": "R1502700050"},
    {"id": "pdv-vernon", "label": "Points De Vue (Vernon)",
     "url": PDV.format("VERNON"), "parser": "pdv", "agrement": "R1502700050"},
    {"id": "anper", "label": "Anper",
     "url": "https://www.permis-a-points-anper.com/stages-eure-27/", "parser": "anper",
     "agrement": "R1902700010"},
    {"id": "axefor", "label": "axefor.fr (votre site)",
     "url": "https://www.axefor.fr/le-permis-a-points.html", "parser": "axefor",
     "agrement": "R2102700010"},
    {"id": "actiroute", "label": "Actiroute",
     "url": "https://www.actiroute.com/stage-permis-a-points-eure-27/", "parser": "actiroute",
     "agrement": "R1302700060", "browser": True, "detail_number": True},
    # stage4points.fr : coopérative de centres (tous organisateurs). On lit la page du département : la
    # liste nationale n'affiche que les 100 premiers stages. « rebase » : nouvel état initial sans alerte.
    {"id": "stage4points", "label": "stage4points.fr",
     "url": "https://www.stage4points.fr/stage-recuperation-point-departement-eure.html", "parser": "s4p",
     "vide_ok": True, "rebase": "departement-27"},
    # points-retour.fr : page du département ; vide à la mise en place (« Aucun stage disponible »).
    {"id": "points-retour", "label": "points-retour.fr",
     "url": "https://points-retour.fr/stage-recuperation-points/normandie/eure", "parser": "retour",
     "vide_ok": True},
    # Second site de vente de Points De Vue : pour l'instant on garde seulement une copie de la page,
    # le temps d'écrire sa lecture (aucun historique, aucune notification).
    {"id": "4pointsdeplus", "label": "4pointsdeplus.fr", "url": "https://4pointsdeplus.fr/stages",
     "snapshot_only": True},
    # Mobilité Club : agrégateur lu comme un visiteur normal (vrai navigateur, robots.txt respecté).
    # « calibration » : on enregistre la page et ce qui est compris, sans toucher à l'historique ni
    # notifier, tant que la lecture n'a pas été vérifiée sur la vraie page.
    {"id": "mobilite", "label": "Mobilité Club",
     "url": "https://mobiliteclub.fr/stages-recuperations-de-points/haute-normandie/?page_index=1",
     "parser": "mobilite", "browser": True, "paginate": "page_index", "calibration": True},
]
# "http" : sites simples ; "browser" : sites qui chargent leur liste en JavaScript (Actiroute)
MODE = os.environ.get("MODE", "http")

CITIES = ["Évreux", "Louviers", "Vernon", "Bernay", "Pont-Audemer", "Les Andelys",
          "Le Neubourg", "Verneuil d'Avre et d'Iton", "Vironvay", "Gisors", "Gaillon",
          "Val-de-Reuil", "Brionne", "Beaumont-le-Roger", "Saint-André-de-l'Eure"]

# ----------------------------------------------------------------- utilitaires


def norm(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


MONTHS = {"janv": 1, "fevr": 2, "mars": 3, "avr": 4, "mai": 5, "juin": 6, "juil": 7,
          "aout": 8, "sept": 9, "oct": 10, "nov": 11, "dec": 12}
MON_RE = r"(janv|fevr|mars|avr|mai|juin|juil|aout|sept|oct|nov|dec)[a-z]*\.?"
WD_RE = r"(?:lun|mar|mer|jeu|ven|sam|dim)[a-z]*\.?"
MONTH_LABELS = ["", "janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août",
                "sept.", "oct.", "nov.", "déc."]
PRICE = re.compile(r"(\d{2,3})(?:[.,]\d{1,2})?\s?€")


def parse_dates(text, today=None):
    """Retourne (début, fin) ou (None, None). Gère '26 et 27 nov.', '30 Nov - 1 Déc'."""
    today = today or datetime.now(TZ).date()
    t = norm(text)
    years = [int(y) for y in re.findall(r"\b(20\d\d)\b", t)]

    def build(d1, m1, d2, m2):
        try:
            y1 = years[0] if years else today.year
            if not years and date(y1, m1, d1) < today - timedelta(days=90):
                y1 += 1
            return date(y1, m1, d1), date(y1 + (1 if m2 < m1 else 0), m2, d2)
        except ValueError:
            return None, None

    rn = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d\d))?\s*(?:au|-|\u2013)\s*(\d{1,2})/(\d{1,2})/(20\d\d)", t)
    if rn:
        try:
            y2 = int(rn.group(6))
            y1 = int(rn.group(3)) if rn.group(3) else (y2 - 1 if int(rn.group(2)) > int(rn.group(5)) else y2)
            return (date(y1, int(rn.group(2)), int(rn.group(1))),
                    date(y2, int(rn.group(5)), int(rn.group(4))))
        except ValueError:
            return None, None
    r2 = re.search(r"\b(\d{1,2})\s+" + MON_RE + r"\s*[-\u2013]\s*(\d{1,2})\s+" + MON_RE, t)
    if r2:
        return build(int(r2.group(1)), MONTHS[r2.group(2)], int(r2.group(3)), MONTHS[r2.group(4)])
    r1 = re.search(r"\b(\d{1,2})\s*[-\u2013]\s*(\d{1,2})\s+" + MON_RE, t)
    if r1:
        mo = MONTHS[r1.group(3)]
        return build(int(r1.group(1)), mo, int(r1.group(2)), mo)
    days = [(m.start(), int(m.group(1))) for m in re.finditer(WD_RE + r"\s+(\d{1,2})\b", t)]
    if not days:
        days = [(m.start(), int(m.group(1)))
                for m in re.finditer(r"\b(\d{1,2})\s+(?=" + MON_RE + ")", t)]
    if not days:
        return None, None
    months = [(m.start(), MONTHS[m.group(1)]) for m in re.finditer(MON_RE, t)]
    m1 = next((mo for pos, mo in months if pos > days[0][0]), None)
    if m1 is None:
        return None, None
    d1 = days[0][1]
    if len(days) >= 2:
        d2 = days[1][1]
        m2 = next((mo for pos, mo in months if pos > days[1][0]), m1)
    else:
        d2, m2 = d1, m1
    years = [int(y) for y in re.findall(r"\b(20\d\d)\b", t)]
    try:
        if years:
            y1 = years[0]
        else:
            y1 = today.year
            if date(y1, m1, d1) < today - timedelta(days=90):
                y1 += 1
        start = date(y1, m1, d1)
        end = date(y1 + (1 if m2 < m1 else 0), m2, d2)
    except ValueError:
        return None, None
    return start, end


def fmt_range(start, end):
    if not start:
        return "?"
    s, e = date.fromisoformat(start), date.fromisoformat(end or start)
    if s == e:
        return f"{s.day} {MONTH_LABELS[s.month]}"
    if s.month == e.month:
        return f"{s.day}-{e.day} {MONTH_LABELS[s.month]}"
    return f"{s.day} {MONTH_LABELS[s.month]}-{e.day} {MONTH_LABELS[e.month]}"


CITY_ALIASES = {"verneuil": "Verneuil d'Avre et d'Iton"}


def find_city(text):
    n = norm(text)
    for c in CITIES:
        if norm(c) in n:
            return c
    for alias, c in CITY_ALIASES.items():
        if alias in n:
            return c
    return "?"


def fetch(url):
    last = None
    for attempt in range(2):
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                             timeout=25)
        except requests.RequestException as e:
            last = e
            time.sleep(3)
            continue
        if r.status_code in (401, 403, 429, 503):
            raise RuntimeError(f"accès refusé (HTTP {r.status_code})")
        r.raise_for_status()
        if len(r.content) < 30000 and b"captcha" in r.content[:8000].lower():
            raise RuntimeError("page de vérification anti-robot")
        return r.content
    raise RuntimeError(f"réseau : {last}")


def fetch_browser(url, more_text="Voir plus de stages", card_sel='a[href*="/stage-recuperation-de-points-"]'):
    """Ouvre la page dans un vrai navigateur et clique sur « Voir plus » jusqu'à tout afficher."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(user_agent=UA, locale="fr-FR")
            page.goto(url, wait_until="networkidle", timeout=45000)
            last = -1
            for _ in range(15):
                n = len(set(page.eval_on_selector_all(
                    card_sel, "els => els.map(e => e.getAttribute('href'))")))
                if n == last:
                    break
                last = n
                btns = page.get_by_text(more_text, exact=False)
                clicked = False
                for i in range(btns.count()):
                    if btns.nth(i).is_visible():
                        try:
                            btns.nth(i).click(timeout=5000)
                            clicked = True
                        except Exception:  # noqa: BLE001
                            pass
                        break
                if not clicked:
                    break
                page.wait_for_timeout(2500)
            content = page.content()
        finally:
            browser.close()
    if len(content) < 30000 and "captcha" in content.lower()[:8000]:
        raise RuntimeError("page de vérification anti-robot")
    return content.encode("utf-8")


def _anti_robot(titre, html_bas):
    t = (titre or "").lower()
    if any(k in t for k in ("just a moment", "attention required", "access denied", "un instant")):
        return True
    return len(html_bas) < 40000 and any(k in html_bas for k in (
        "captcha", "cf-challenge", "challenge-platform", "just a moment", "are you a robot",
        "etes-vous un robot", "êtes-vous un robot", "access denied"))


def fetch_browser_pages(url, param="page_index", max_pages=4, pause_ms=3000, tolerant=False):
    """Lit les pages 1, 2, 3… d'une liste dans un vrai navigateur, comme un visiteur normal.
    S'arrête (erreur) si robots.txt l'interdit, en cas de refus (401/403/429/503) ou de contrôle
    anti-robot : on ne cherche jamais à contourner."""
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
    from urllib.robotparser import RobotFileParser
    from playwright.sync_api import sync_playwright
    u = urlparse(url)
    parts, vues = [], set()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            ctx = browser.new_context(user_agent=UA, locale="fr-FR")
            try:
                rr = ctx.request.get(f"{u.scheme}://{u.netloc}/robots.txt", timeout=15000)
                if rr.ok:
                    rp = RobotFileParser()
                    rp.parse(rr.text().splitlines())
                    if not rp.can_fetch("*", url):
                        raise PermissionError("robots.txt du site interdit la lecture automatique de cette page")
            except PermissionError as e:
                raise RuntimeError(str(e)) from e
            except Exception:  # noqa: BLE001  (robots.txt illisible : on continue prudemment)
                pass
            page = ctx.new_page()
            for n in range(1, max_pages + 1):
                q = dict(parse_qsl(u.query))
                q[param] = str(n)
                try:
                    # « networkidle » n'arrive jamais sur les sites qui gardent des échanges ouverts :
                    # on attend le chargement de la page, puis on laisse le JavaScript s'afficher.
                    resp = page.goto(urlunparse(u._replace(query=urlencode(q))),
                                     wait_until="domcontentloaded", timeout=45000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:  # noqa: BLE001
                        page.wait_for_timeout(3000)
                except Exception as e:  # noqa: BLE001
                    if tolerant and parts:
                        break  # calibrage : on garde les pages déjà lues
                    raise RuntimeError(f"page {n} illisible : {str(e).splitlines()[0]}") from e
                status = resp.status if resp else 0
                if status in (401, 403, 429, 503):
                    raise RuntimeError(f"accès refusé (HTTP {status})")
                html_page = page.content()
                if _anti_robot(page.title(), html_page.lower()):
                    raise RuntimeError("page de vérification anti-robot")
                texte = clean(BeautifulSoup(html_page, "html.parser").get_text(" "))
                sig = hash(texte)
                if sig in vues or not PRICE.search(texte):
                    break  # page déjà vue (fin de liste) ou sans stage
                vues.add(sig)
                parts.append(f"<!-- page {n} -->\n{html_page}")
                page.wait_for_timeout(pause_ms)
        finally:
            browser.close()
    if not parts:
        raise RuntimeError("aucune page de stages reçue")
    return "\n".join(parts).encode("utf-8")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    txt = json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == txt:
                return
    except FileNotFoundError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt)


# --------------------------------------------------------------------- parseurs


def make_rec(src, key, city, start, end, price, status, places, agrement, number, serial, url,
             agr):
    org = agr.get(agrement) if agrement else None
    if not org:
        org = f"Inconnu ({agrement})" if agrement else "Inconnu"
    return {
        "key": key, "source": src["id"], "city": city,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "price": price, "status": status, "places": places,
        "agrement": agrement, "organiser": org, "number": number, "serial": serial,
        "url": url, "own": agrement == OWN_AGREMENT,
    }


def parse_srp(content, src, agr):
    soup = BeautifulSoup(content, "html.parser")
    pat = re.compile(r"stageid=(\d+)|stage-point-(\d+)-")

    def ids_of(node):
        found = set()
        for a in node.find_all("a", href=True):
            for m in pat.finditer(a["href"]):
                found.add(m.group(1) or m.group(2))
        return found

    out = {}
    for a in soup.find_all("a", href=pat):
        m = pat.search(a["href"])
        sid = m.group(1) or m.group(2)
        if sid in out:
            continue
        best, node = None, a
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]"):
            node = node.parent
            if ids_of(node) - {sid}:
                break
            txt = clean(node.get_text(" "))
            if PRICE.search(txt) and parse_dates(txt)[0]:
                best = node
        if best is None:
            continue
        txt = clean(best.get_text(" "))
        start, end = parse_dates(txt)
        price = int(PRICE.search(txt).group(1))
        num = re.search(r"\b(\d{2})R(\d{14,16})\b", txt)
        agrement = serial = number = None
        if num:
            number = num.group(0)
            agrement = "R" + num.group(2)[:10]
            serial = int(num.group(2)[10:] or 0)
        detail = next((x["href"] for x in best.find_all("a", href=True)
                       if re.search(r"stage-point-\d+-", x["href"])), None)
        city = None
        if detail:
            slug = re.search(r"stage-point-\d+-([a-z0-9\-]+)", detail)
            if slug:
                city = next((c for c in CITIES
                             if norm(c).replace(" ", "-").replace("'", "-") == slug.group(1)), None)
        city = city or find_city(txt)
        url = detail or a["href"]
        if url.startswith("/"):
            url = "https://www.stage-recuperation-points.com" + url
        n = norm(txt)
        if "complet" in n and "incomplet" not in n:
            status = "complet"
        elif "dernieres places" in n or "derniere place" in n:
            status = "dernieres"
        elif "places disponibles" in n or "place disponible" in n:
            status = "dispo"
        else:
            status = "?"
        out["srp:" + sid] = make_rec(src, "srp:" + sid, city, start, end, price, status, None,
                                     agrement, number, serial, url, agr)
    return list(out.values())


def pdv_aucun_stage(content):
    """Vrai si la page Points De Vue dit elle-même qu'il n'y a aucun stage."""
    return "there are no events found" in norm(BeautifulSoup(content, "html.parser").get_text(" "))


def parse_pdv_lieux(content):
    """Lieux proposés dans le menu « Sélectionner un lieu de stage » de Points De Vue."""
    menu = BeautifulSoup(content, "html.parser").find("select", attrs={"name": "location_id"})
    if menu is None:
        return []
    return [clean(o.get_text()) for o in menu.find_all("option") if o.get("value") not in (None, "", "0")]


def commune_du_27(nom):
    """True / False selon que le lieu est une commune de l'Eure ; None si l'annuaire ne répond pas."""
    def cle(s):
        return re.sub(r"[^a-z0-9]+", " ", norm(s)).strip()
    try:
        r = requests.get("https://geo.api.gouv.fr/communes",
                         params={"nom": nom, "codeDepartement": "27", "fields": "nom"}, timeout=15)
        r.raise_for_status()
        return any(cle(c["nom"]) == cle(nom) for c in r.json())
    except (requests.RequestException, ValueError):
        return None


def suivre_lieux(now, content, src, meta):
    """Compare le menu des lieux au passage précédent. Renvoie un événement LIEU pour chaque lieu qui
    apparaît (ou réapparaît) et se trouve dans l'Eure."""
    lieux = parse_pdv_lieux(content)
    if not lieux:
        return []
    connus = meta.get("pdv_lieux")
    retenus, ev = [], []
    for nom in lieux:
        if connus is None or nom in connus:
            retenus.append(nom)
            continue
        dans_27 = commune_du_27(nom)
        if dans_27 is None:
            continue  # non mémorisé : on revérifiera au prochain passage
        retenus.append(nom)
        if dans_27:
            rec = {"source": src["id"], "key": "lieu:" + nom, "organiser": "Points De Vue", "city": nom,
                   "start": None, "end": None, "own": False, "number": None}
            ev.append(event(now, "LIEU", rec))
    meta["pdv_lieux"] = sorted(retenus)
    return ev


def parse_pdv(content, src, agr):
    soup = BeautifulSoup(content, "html.parser")
    out = {}
    if pdv_aucun_stage(content):
        return []  # le site indique qu'il n'y a aucun stage : ce n'est pas une erreur
    for tr in soup.find_all("tr"):
        txt = clean(tr.get_text(" "))
        if "€" not in txt:
            continue
        start, end = parse_dates(txt)
        if not start:
            continue
        hrefs = [a["href"] for a in tr.find_all("a", href=True)]
        eid = None
        for h in hrefs:
            m = re.search(r"(?:event_id|[?&]id)=(\d+)", h) or re.search(r"/(\d{3,6})(?:[-/.]|$)", h)
            if m:
                eid = m.group(1)
                break
        key = "pdv:" + (eid or f"{find_city(txt)}|{start.isoformat()}")
        cells = [clean(td.get_text(" ")) for td in tr.find_all(["td", "th"])]
        places = None
        for c in cells:
            if re.fullmatch(r"\d{1,3}", c):
                places = int(c)
        n = norm(txt)
        closed = "clos" in n
        if closed or places == 0:
            status = "clos" if closed else "complet"
        else:
            status = "ouvert"
        price = int(PRICE.search(txt).group(1))
        out[key] = make_rec(src, key, find_city(txt), start, end, price, status, places,
                            src["agrement"], None, None, src["url"], agr)
    return list(out.values())


def generic_cards(soup):
    cands = []
    for node in soup.find_all(["tr", "li", "article", "div", "section", "a"]):
        txt = clean(node.get_text(" "))
        if len(txt) > 700 or not PRICE.search(txt) or not parse_dates(txt)[0]:
            continue
        cands.append((node, txt))
    ids = {id(n) for n, _ in cands}
    return [(n, t) for n, t in cands
            if not any(id(d) in ids for d in n.find_all(True) if d is not n)]


def parse_anper(content, src, agr):
    soup = BeautifulSoup(content, "html.parser")
    out = {}
    for node, txt in generic_cards(soup):
        start, end = parse_dates(txt)
        city = find_city(txt)
        blob = " ".join([x.get("href", "") for x in node.find_all("a")] +
                        [str(v) for v in node.attrs.values() if isinstance(v, str)])
        m = re.search(r"(?:id|stage|stageid|session)[=/_-]?(\d{3,6})", blob)
        key = "anper:" + (m.group(1) if m else f"{city}|{start.isoformat()}")
        price = int(PRICE.search(txt).group(1))
        out[key] = make_rec(src, key, city, start, end, price, "?", None, src["agrement"],
                            None, None, src["url"], agr)
    return list(out.values())


def parse_actiroute(content, src, agr):
    soup = BeautifulSoup(content, "html.parser")
    pat = re.compile(r"/stage-recuperation-de-points-([0-9a-z]+)/?")

    def ids_of(node):
        return {pat.search(a["href"]).group(1) for a in node.find_all("a", href=pat)}

    out = {}
    for a in soup.find_all("a", href=pat):
        sid = pat.search(a["href"]).group(1)
        if sid in out:
            continue
        best, node = None, a
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]"):
            node = node.parent
            if ids_of(node) - {sid}:
                break
            txt = clean(node.get_text(" "))
            if PRICE.search(txt) and parse_dates(txt)[0]:
                best = node
        if best is None:
            continue
        txt = clean(best.get_text(" "))
        start, end = parse_dates(txt)
        price = int(PRICE.search(txt).group(1))
        ag = re.search(r"\bR\s?(\d{2})\s?(\d{3})\s?(\d{4})\s?(\d)\b", txt)
        agrement = "R" + "".join(ag.groups()) if ag else src["agrement"]
        url = a["href"]
        if url.startswith("/"):
            url = "https://www.actiroute.com" + url
        key = "actiroute:" + sid
        out[key] = make_rec(src, key, find_city(txt), start, end, price, "?", None, agrement,
                            None, None, url, agr)
    announced = re.search(r"(\d+)\s+stages?\s+de\s+recuperation", norm(soup.get_text(" ")))
    if announced and len(out) < int(announced.group(1)):
        raise RuntimeError(f"lecture incomplète : {len(out)} stages sur {announced.group(1)} annoncés")
    return list(out.values())


def enrichir_numeros(cur, prev, max_fetch=20):
    """Actiroute n'affiche le numéro unique du stage (« Numéro de déclaration du stage : 26R13…») que
    sur la fiche de chaque stage. On le lit une seule fois par stage (à sa création), puis on le
    reprend de l'état précédent. Un échec n'est pas bloquant : le stage est retenté au passage suivant."""
    n = 0
    for key, r in cur.items():
        if r.get("number"):
            continue
        old = prev.get(key)
        if old and old.get("number"):
            r["number"], r["serial"] = old["number"], old.get("serial")
            continue
        if n >= max_fetch:
            break
        n += 1
        try:
            try:
                page = fetch(r["url"])
            except Exception:  # noqa: BLE001  (site qui refuse le client simple : vrai navigateur)
                page = fetch_browser(r["url"])
            txt = clean(BeautifulSoup(page, "html.parser").get_text(" "))
        except Exception as e:  # noqa: BLE001
            print(f"n° introuvable pour {key} : {type(e).__name__}")
            continue
        m = (re.search(r"Num[ée]ro de d[ée]claration du stage\s*:?\s*(\d{2})R(\d{14,16})\b", txt, re.I)
             or re.search(r"\b(\d{2})R(\d{14,16})\b", txt))
        if m:
            r["number"] = f"{m.group(1)}R{m.group(2)}"
            r["serial"] = int(m.group(2)[10:] or 0)
        time.sleep(1)


def lire_fiches_s4p(cur, prev, agr):
    """Sur stage4points.fr, les places restantes et l'agrément sont sur la fiche de chaque stage (on ne
    lit que celles de l'Eure). Si une fiche est illisible, on garde les valeurs du passage précédent."""
    for key, r in cur.items():
        old = prev.get(key) or {}
        try:
            txt = clean(BeautifulSoup(fetch(r["url"]), "html.parser").get_text(" "))
        except Exception as e:  # noqa: BLE001
            print(f"fiche illisible pour {key} : {type(e).__name__}")
            txt = ""
        mp = re.search(r"(\d+)\s*place\(?s?\)?\s+au moment", txt)
        r["places"] = int(mp.group(1)) if mp else old.get("places", r["places"])
        if r["places"] == 0:
            r["status"] = "complet"
        ag = re.search(r"\bR\s?(\d{2})\s?(\d{3})\s?(\d{4})\s?(\d)\b", txt)
        code = "R" + "".join(ag.groups()) if ag else old.get("agrement")
        if code:
            r["agrement"], r["own"] = code, code == OWN_AGREMENT
            r["organiser"] = agr.get(code, f"Inconnu ({code})")
        time.sleep(1)


def parse_axefor(content, src, agr):
    """Site d'Axéfor : un bloc par stage, qui commence par « Du jj/mm/aaaa au jj/mm/aaaa » et contient
    le prix, l'adresse (donc la ville), les places et le n° d'identification. On découpe le texte de la
    page sur ces débuts de bloc, ce qui ne dépend pas de la structure HTML."""
    soup = BeautifulSoup(content, "html.parser")
    text = clean(soup.get_text(" "))
    marks = list(re.finditer(r"Du \d{2}/\d{2}/\d{4} au \d{2}/\d{2}/\d{4}", text))
    out = {}
    for i, mk in enumerate(marks):
        fin = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        bloc = text[mk.start():min(fin, mk.start() + 450)]
        num = re.search(r"\b(\d{2})R(\d{14,16})\b", bloc)
        if num:
            bloc = bloc[:num.end() + 20]  # le reste (bas de page) n'appartient pas au stage
        start, end = parse_dates(bloc)
        pm = PRICE.search(bloc)
        if not start or not pm:
            continue
        city = find_city(bloc)
        agrement = "R" + num.group(2)[:10] if num else src["agrement"]
        key = "axefor:" + (num.group(0) if num else f"{city}|{start.isoformat()}")
        n = norm(bloc)
        places = None
        mp = (re.search(r"places?\s+disponibles?\D{0,6}(\d+)", n)
              or re.search(r"(\d+)\s+places?\s+disponibles?", n))
        if "complet" in n:
            status, places = "complet", 0
        elif mp:
            status, places = "ouvert", int(mp.group(1))
        else:
            status = "?"
        out[key] = make_rec(src, key, city, start, end, int(pm.group(1)), status, places, agrement,
                            num.group(0) if num else None,
                            int(num.group(2)[10:] or 0) if num else None, src["url"], agr)
    if out:
        return list(out.values())
    return parse_axefor_cartes(content, src, agr)  # secours : ancienne méthode, si la page change


def parse_axefor_cartes(content, src, agr):
    """Ancienne méthode (cartes détectées par la structure HTML), gardée en secours."""
    soup = BeautifulSoup(content, "html.parser")
    out = {}
    for node, txt in generic_cards(soup):
        start, end = parse_dates(txt)
        num = re.search(r"\b(\d{2})R(\d{14,16})\b", txt)
        city = find_city(txt)
        agrement = "R" + num.group(2)[:10] if num else src["agrement"]
        key = "axefor:" + (num.group(0) if num else f"{city}|{start.isoformat()}")
        n = norm(txt)
        places = None
        mp = re.search(r"places?\s+disponibles?\D{0,6}(\d+)", n) or re.search(r"(\d+)\s+places?\s+disponibles?", n)
        if "complet" in n:
            status, places = "complet", 0
        elif mp:
            status, places = "ouvert", int(mp.group(1))
        else:
            status = "?"
        price = int(PRICE.search(txt).group(1))
        out[key] = make_rec(src, key, city, start, end, price, status, places, agrement,
                            num.group(0) if num else None,
                            int(num.group(2)[10:] or 0) if num else None, src["url"], agr)
    return list(out.values())


def parse_mobilite(content, src, agr):
    """Mobilité Club (lecture tolérante, à caler sur la vraie page) : une carte par stage avec dates,
    prix et ville ; l'organisateur est reconnu par son n° d'agrément ou par son nom."""
    soup = BeautifulSoup(content, "html.parser")
    out = {}
    for node, txt in generic_cards(soup):
        start, end = parse_dates(txt)
        city = find_city(txt)
        if city == "?" or not start:
            continue
        price = int(PRICE.search(txt).group(1))
        n = norm(txt)
        num = re.search(r"\b(\d{2})R(\d{14,16})\b", txt)
        ag = re.search(r"\bR\s?(\d{2})\s?(\d{3})\s?(\d{4})\s?(\d)\b", txt)
        agrement = ("R" + num.group(2)[:10]) if num else ("R" + "".join(ag.groups()) if ag else None)
        if not agrement:
            for code, nom in agr.items():
                if norm(nom) in n:
                    agrement = code
                    break
        links = [a.get("href", "") for a in node.find_all("a")]
        m = re.search(r"(?:id|stage|session)[=/_-]?(\d{3,8})", " ".join(links))
        key = "mobilite:" + (num.group(0) if num else m.group(1) if m else f"{city}|{start.isoformat()}|{price}")
        places = None
        mp = (re.search(r"places?\s+disponibles?\D{0,6}(\d+)", n)
              or re.search(r"(\d+)\s+places?\s+(?:disponibles?|restantes?)", n))
        if re.search(r"\bcomplet\b", n):
            status, places = "complet", 0
        elif mp:
            status, places = "ouvert", int(mp.group(1))
        else:
            status = "?"
        href = next((x for x in links if x), src["url"])
        if href.startswith("/"):
            href = "https://mobiliteclub.fr" + href
        out[key] = make_rec(src, key, city, start, end, price, status, places, agrement,
                            num.group(0) if num else None,
                            int(num.group(2)[10:] or 0) if num else None, href, agr)
    return list(out.values())


S4P_URL = re.compile(r"(?:^|/)stage-([a-z0-9\-]+?)-(\d{1,2})-([a-z]+)-(20\d\d),(\d+)\.html")
S4P_PRIX = re.compile(r"(\d{2,3})(?:[.,]\d{2})?\s?(?:€|EUR)")
S4P_MOIS = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre",
            "octobre", "novembre", "decembre"]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", norm(s)).strip("-")


def parse_s4p(content, src, agr):
    """stage4points.fr : la ville, la date et l'identifiant sont lus dans l'adresse de la fiche, le prix
    et l'organisateur dans la carte du stage. Seules les communes de l'Eure sont gardées."""
    soup = BeautifulSoup(content, "html.parser")
    villes = {slug(c): c for c in CITIES}
    out, lus, dans_27 = {}, 0, {}
    for a in soup.find_all("a", href=S4P_URL):
        nom, jour_, mois, annee, sid = S4P_URL.search(a["href"]).groups()
        lus += 1
        city = villes.get(nom)
        if not city:  # commune de l'Eure absente de la liste : on vérifie auprès de l'annuaire
            if nom not in dans_27 and len(dans_27) < 15:
                dans_27[nom] = commune_du_27(nom.replace("-", " "))
            city = nom.replace("-", " ").title() if dans_27.get(nom) else None
        if not city or mois not in S4P_MOIS or "s4p:" + sid in out:
            continue
        carte, node = None, a
        while node is not None and node.name not in ("body", "html", "[document]"):
            if {S4P_URL.search(x["href"]).group(5) for x in [node, *node.find_all("a")]
                    if x.name == "a" and S4P_URL.search(x.get("href", ""))} - {sid}:
                break
            txt = clean(node.get_text(" "))
            if S4P_PRIX.search(txt):
                carte = txt  # la plus grande zone qui ne concerne que ce stage
            node = node.parent
        if carte is None:
            raise RuntimeError(f"prix illisible pour le stage de {city}")
        start = date(int(annee), S4P_MOIS.index(mois) + 1, int(jour_))
        n = norm(carte)
        agrement = next((code for code, org in agr.items() if norm(org) in n), None)
        mp = re.search(r"(\d+)\s+places?", n)
        places = int(mp.group(1)) if mp else None
        status = "complet" if re.search(r"\bcomplet\b", n) else "?"
        url = urljoin(src["url"], a["href"])
        out["s4p:" + sid] = make_rec(src, "s4p:" + sid, city, start, start + timedelta(days=1),
                                     int(S4P_PRIX.search(carte).group(1)), status, places, agrement,
                                     None, None, url, agr)
    if not lus:
        raise RuntimeError("aucun stage lu (structure de la page changée ?)")
    return list(out.values())


def parse_retour(content, src, agr):
    """points-retour.fr : une carte par stage, avec un lien /stage/<identifiant>. On garde les stages
    dont le code postal est dans l'Eure (ou, sans code postal, dont la ville est connue)."""
    soup = BeautifulSoup(content, "html.parser")
    pat = re.compile(r"(?:^|/)stage/([0-9a-f]{8}-[0-9a-f-]{27})")
    out, ids = {}, set()
    for a in soup.find_all("a", href=pat):
        sid = pat.search(a["href"]).group(1)
        ids.add(sid)
        if "points-retour:" + sid in out:
            continue
        carte, node = None, a
        while node is not None and node.name not in ("body", "html", "[document]"):
            liens = [node] if node.name == "a" else node.find_all("a", href=pat)
            if {pat.search(x["href"]).group(1) for x in liens if pat.search(x.get("href", ""))} - {sid}:
                break
            txt = clean(node.get_text(" "))
            if PRICE.search(txt):
                carte = txt
            node = node.parent
        jours = re.findall(r"\b(\d{2})/(\d{2})/(20\d\d)\b", carte or "")
        if not jours:
            raise RuntimeError("carte de stage illisible (structure de la page changée ?)")
        cp = re.search(r"\((\d{5})\)", carte)
        city = find_city(carte)
        if cp:
            if not cp.group(1).startswith("27"):
                continue
            if city == "?":
                avant = re.search(r"([A-ZÉÈ][\w'\- ]{1,40}?)\s*\(" + cp.group(1), carte)
                city = avant.group(1).strip() if avant else cp.group(1)
        elif city == "?":
            continue
        start, end = (date(int(y), int(m), int(d)) for d, m, y in (jours[0], jours[-1]))
        out["points-retour:" + sid] = make_rec(
            src, "points-retour:" + sid, city, start, end, int(PRICE.search(carte).group(1)), "?", None,
            None, None, None, urljoin(src["url"], a["href"]), agr)
        out["points-retour:" + sid]["organiser"] = "Organisateur non indiqué"
    if not ids and "aucun stage disponible" not in norm(soup.get_text(" ")):
        raise RuntimeError("aucun stage lu (structure de la page changée ?)")
    return list(out.values())


PARSERS = {"retour": parse_retour, "s4p": parse_s4p, "srp": parse_srp, "pdv": parse_pdv, "anper": parse_anper, "actiroute": parse_actiroute,
           "axefor": parse_axefor, "mobilite": parse_mobilite}


def learn_organiser(agr, code, url):
    """Lit la page de détail pour apprendre le nom d'un organisateur inconnu."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        text = clean(BeautifulSoup(r.content, "html.parser").get_text(" "))
        m = re.search(r"d[ée]livr[ée]e? [àa]\s+(.{2,80}?)\s+par\s+le\s+Pr", text)
        if m:
            agr[code] = m.group(1).strip()
            return True
    except Exception:
        pass
    return False


# ------------------------------------------------------------ événements et ntfy

EVENT_COLS = ["ts", "source", "key", "type", "organiser", "city", "start", "end", "price_old",
              "price_new", "status_old", "status_new", "places_old", "places_new",
              "days_before", "own", "number"]


def event(now, etype, rec, **kw):
    e = {c: "" for c in EVENT_COLS}
    e.update({"ts": now.isoformat(timespec="seconds"), "source": rec["source"],
              "key": rec["key"], "type": etype, "organiser": rec["organiser"],
              "city": rec["city"], "start": rec["start"] or "", "end": rec.get("end") or "",
              "own": int(rec["own"]), "number": rec.get("number") or ""})
    e.update(kw)
    return e


def diff(now, prev, cur):
    today = now.date()
    ev = []
    for k, c in cur.items():
        p = prev.get(k)
        if p is None:
            c["first_seen"] = now.isoformat(timespec="seconds")
            ev.append(event(now, "NOUVEAU", c, price_new=c["price"], status_new=c["status"],
                            places_new="" if c["places"] is None else c["places"],
                            days_before=(date.fromisoformat(c["start"]) - today).days
                            if c["start"] else ""))
            continue
        c["first_seen"] = p.get("first_seen", "")
        if p["price"] != c["price"]:
            ev.append(event(now, "PRIX", c, price_old=p["price"], price_new=c["price"]))
        if p["status"] != c["status"]:
            ev.append(event(now, "STATUT", c, status_old=p["status"], status_new=c["status"]))
        if p.get("places") != c.get("places"):
            ev.append(event(now, "PLACES", c, places_old="" if p.get("places") is None else p["places"],
                            places_new="" if c["places"] is None else c["places"]))
    for k, p in prev.items():
        if k in cur:
            continue
        # un stage qui disparaît le jour de son début, ou après, n'est pas une annulation
        began = date.fromisoformat(p["start"]) if p.get("start") else None
        etype = "TERMINE" if began and began <= today else "SUPPRIME"
        days = (date.fromisoformat(p["start"]) - today).days if p.get("start") else ""
        ev.append(event(now, etype, p, price_old=p["price"], status_old=p["status"],
                        days_before=days))
    return ev


def should_notify(e):
    if e["own"] and not NOTIFY_OWN:
        return False
    if e["type"] in ("NOUVEAU", "SUPPRIME", "PRIX", "STATUT"):
        return True
    return e["type"] == "PLACES" and str(e["places_new"]) == "0"


SITE = {"axefor": "axefor.fr", "srp-eure": "stage-recuperation-points.com", "pdv-louviers": "stage-pointsdevue.fr",
        "pdv-vernon": "stage-pointsdevue.fr", "anper": "permis-a-points-anper.com",
        "actiroute": "actiroute.com", "stage4points": "stage4points.fr",
        "points-retour": "points-retour.fr"}


def message(e):
    num = f" · n° {e['number']}" if e.get("number") else ""
    who = f"{e['organiser']} {e['city']} (sur {SITE.get(e['source'], e['source'])}{num})"
    d = fmt_range(e["start"] or None, e["end"] or None)
    t = e["type"]
    if t == "LIEU":
        return f"Nouveau lieu dans l'Eure : {e['organiser']} propose désormais {e['city']}", 4
    if t == "NOUVEAU":
        return f"Nouveau stage : {who}, {d}, {e['price_new']} €", 3
    if t == "PRIX":
        down = e["price_new"] < e["price_old"]
        return f"Prix {'en baisse' if down else 'en hausse'} : {who}, {d} : {e['price_old']} → {e['price_new']} €", 4
    if t == "STATUT":
        return f"Statut : {who}, {d} : {e['status_old']} → {e['status_new']}", 3
    if t == "SUPPRIME":
        return (f"Stage supprimé : {who}, {d}, à J-{e['days_before']} "
                f"(dernier statut : {e['status_old']})"), 4
    if t == "PLACES":
        return f"Plus de places : {who}, {d}", 3
    return f"{t} : {who}", 3


def notify(title, body, priority=3):
    if not TOPIC:
        print("NTFY_TOPIC absent : notification non envoyée")
        return
    try:
        r = requests.post("https://ntfy.sh/", json={"topic": TOPIC, "title": title,
                                                    "message": body, "priority": priority},
                          timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"échec ntfy : {type(e).__name__}")


def append_events(events):
    if not events:
        return
    path = os.path.join(DATA, "events.csv")
    new = not os.path.exists(path)
    if not new:  # ancien journal sans colonne « number » : on l'ajoute (vide) une fois pour toutes
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        if rows and "number" not in rows[0]:
            rows[0].append("number")
            rows[1:] = [r + [""] * (len(rows[0]) - len(r)) for r in rows[1:]]
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=EVENT_COLS)
        if new:
            w.writeheader()
        w.writerows(events)


# --------------------------------------------------- taux de réalisation par organisateur

TAUX_RE = re.compile(r"(\d{1,3})\s*%\s+des\s+stages\s+programm\w+\s+sur\s+cet\s+agr\w+\s+depuis\s+les\s+"
                     r"(\d+)\s+derniers\s+mois", re.I)


def maj_taux(state, agr, now):
    """Une fois par jour : lit, sur la fiche d'un stage de l'agrégateur, le taux de réalisation de
    chaque organisateur (« 93 % des stages programmés sur cet agrément depuis les 6 derniers mois
    ont été réalisés »). Dernières valeurs dans taux.json, historique des changements dans taux.csv."""
    path = os.path.join(DATA, "taux.json")
    taux = load_json(path, {})
    today = now.date().isoformat()
    if taux.get("_date") == today:
        return
    urls = {}
    for r in state["sources"].get("srp-eure", {}).get("stages", {}).values():
        if r.get("agrement") and r.get("url") and r["agrement"] not in urls:
            urls[r["agrement"]] = r["url"]
    hist = []
    for code, url in urls.items():
        try:
            txt = clean(BeautifulSoup(fetch(url), "html.parser").get_text(" "))
        except Exception:  # noqa: BLE001
            continue
        m = TAUX_RE.search(txt)
        if not m:
            continue
        org = agr.get(code, code)
        new = {"pct": int(m.group(1)), "mois": int(m.group(2)), "agrement": code, "date": today}
        if taux.get(org, {}).get("pct") != new["pct"]:
            hist.append([now.isoformat(timespec="seconds"), org, code, new["pct"], new["mois"]])
        taux[org] = new
        time.sleep(1)
    taux["_date"] = today
    save_json(path, taux)
    if hist:
        hpath = os.path.join(DATA, "taux.csv")
        new_file = not os.path.exists(hpath)
        with open(hpath, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["ts", "organiser", "agrement", "pct", "mois"])
            w.writerows(hist)


# ------------------------------------------------------------------------ main


def main():
    now = datetime.now(TZ)
    os.makedirs(DATA, exist_ok=True)
    state = load_json(os.path.join(DATA, "state.json"), {"_meta": {}, "sources": {}})
    learned = load_json(os.path.join(DATA, "agrements.json"), {})
    agr = {**AGREMENTS, **learned}
    all_events, notifs, baselines = [], [], []
    stats = load_json(os.path.join(DATA, "last_run.json"), {})
    learn_budget = 3
    lieux_lus = False

    for src in SOURCES:
        if bool(src.get("browser")) != (MODE == "browser"):
            continue
        if src.get("snapshot_only"):
            snap = os.path.join(DATA, "snapshots", f"{src['id']}.html")
            if not os.path.exists(snap):
                try:
                    content = fetch(src["url"])
                    os.makedirs(os.path.dirname(snap), exist_ok=True)
                    with open(snap, "wb") as f:
                        f.write(content)
                except Exception as e:  # noqa: BLE001
                    print(f"[{src['id']}] copie impossible : {e}")
            continue
        s = state["sources"].setdefault(src["id"], {"stages": {}, "fail": 0, "alerted": False,
                                                    "baseline": False})
        if src.get("rebase") and s.get("rebase") != src["rebase"]:
            s["baseline"], s["rebase"], s["stages"] = False, src["rebase"], {}
        prev = s["stages"]
        content, err = None, None
        try:
            if src.get("paginate"):
                content = fetch_browser_pages(src["url"], src["paginate"],
                                              tolerant=bool(src.get("calibration")))
            elif src.get("browser"):
                content = fetch_browser(src["url"])
            else:
                content = fetch(src["url"])
            if src["parser"] == "pdv" and not lieux_lus and parse_pdv_lieux(content):
                lieux_lus = True
                for e in suivre_lieux(now, content, src, state["_meta"]):
                    all_events.append(e)
                    notifs.append(("Veille stages", *message(e)))
            recs = PARSERS[src["parser"]](content, src, agr)
            if src["parser"] == "srp":
                for r in recs:
                    if r["agrement"] and r["agrement"] not in agr and learn_budget > 0:
                        learn_budget -= 1
                        if learn_organiser(agr, r["agrement"], r["url"]):
                            learned[r["agrement"]] = agr[r["agrement"]]
                            notifs.append(("Nouvel organisateur identifié",
                                           f"{agr[r['agrement']]} ({r['agrement']})", 3))
                for r in recs:
                    r["organiser"] = agr.get(r["agrement"], r["organiser"])
            cur = {r["key"]: r for r in recs}
            vide_normal = src.get("vide_ok") or (src["parser"] == "pdv" and pdv_aucun_stage(content))
            if not cur and not vide_normal:
                raise RuntimeError("aucun stage lu (structure de la page changée ?)")
            if len(prev) >= 4 and len(cur) < 0.5 * len(prev):
                raise RuntimeError(f"lecture suspecte : {len(cur)} stages au lieu de {len(prev)}")
            if src["parser"] == "s4p":
                lire_fiches_s4p(cur, prev, agr)
            if src.get("detail_number"):
                enrichir_numeros(cur, prev)
        except Exception as e:  # noqa: BLE001
            err = str(e)

        n_ok = len(prev) if err else len(cur)
        stats[src["id"]] = {"ok": err is None, "error": err, "count": n_ok}
        if err is None:
            sample = next(iter(cur.values()), None)
            stats[src["id"]]["parse_quality"] = {
                "n": len(cur), "price": sum(1 for r in cur.values() if r["price"]),
                "start": sum(1 for r in cur.values() if r["start"]),
                "city_known": sum(1 for r in cur.values() if r["city"] != "?"),
                "agrement": sum(1 for r in cur.values() if r["agrement"]),
                "status_known": sum(1 for r in cur.values() if r["status"] != "?"),
                "own": sum(1 for r in cur.values() if r["own"]),
            }
            stats[src["id"]]["sample"] = sample

        if src.get("calibration"):
            # lecture à vérifier : on garde la page et un aperçu, jamais d'historique ni de notification
            if content is not None:
                snap = os.path.join(DATA, "snapshots", f"{src['id']}.html")
                os.makedirs(os.path.dirname(snap), exist_ok=True)
                with open(snap, "wb") as f:
                    f.write(content)
            if err is None:
                stats[src["id"]]["apercu"] = list(cur.values())[:8]
            print(f"[{src['id']}] CALIBRAGE : " + (f"erreur : {err}" if err else f"{len(cur)} stages lus"))
            s["stages"], s["baseline"] = {}, False
            continue

        if err:
            s["fail"] = min(s["fail"] + 1, 3)
            print(f"[{src['id']}] ERREUR : {err}")
            snap = os.path.join(DATA, "snapshots", f"{src['id']}.html")
            if content is not None:
                os.makedirs(os.path.dirname(snap), exist_ok=True)
                with open(snap, "wb") as f:
                    f.write(content)
            if s["fail"] >= 3 and not s["alerted"]:
                notifs.append((f"Veille : {src['label']} illisible",
                               f"{err}. Dernier état connu conservé.", 4))
                s["alerted"] = True
            continue

        if s["alerted"]:
            notifs.append((f"Veille : {src['label']} de nouveau lisible", "", 3))
        s["fail"], s["alerted"] = 0, False

        if not s["baseline"]:
            for r in cur.values():
                r["first_seen"] = now.isoformat(timespec="seconds")
            s["stages"], s["baseline"] = cur, True
            all_events += [event(now, "BASELINE", r, price_new=r["price"], status_new=r["status"])
                           for r in cur.values()]
            baselines.append(f"{src['label']} : {len(cur)} stages")
            snap = os.path.join(DATA, "snapshots", f"{src['id']}.html")
            os.makedirs(os.path.dirname(snap), exist_ok=True)
            with open(snap, "wb") as f:
                f.write(content)
            print(f"[{src['id']}] état initial : {len(cur)} stages")
            continue

        ev = diff(now, prev, cur)
        s["stages"] = cur
        all_events += ev
        for e in ev:
            if should_notify(e):
                body, prio = message(e)
                notifs.append(("Veille stages", body, prio))
        print(f"[{src['id']}] {len(cur)} stages, {len(ev)} événement(s)")

    if baselines:
        notifs.append(("Veille initialisée", "\n".join(baselines), 3))

    # pas d'inondation de notifications : au-delà de 6, un seul récapitulatif
    if len(notifs) > 6:
        body = "\n".join(b for _, b, _ in notifs[:12])
        notifs = [("Veille stages : %d changements" % len(notifs), body, 4)]
    for title, body, prio in notifs:
        notify(title, body, prio)

    today = now.date().isoformat()
    if state["_meta"].get("heartbeat") != today:
        state["_meta"]["heartbeat"] = today
    append_events([e for e in all_events])
    if MODE != "browser":
        maj_taux(state, agr, now)
    save_json(os.path.join(DATA, "state.json"), state)
    save_json(os.path.join(DATA, "last_run.json"), stats)
    if learned:
        save_json(os.path.join(DATA, "agrements.json"), learned)
    return 0


if __name__ == "__main__":
    sys.exit(main())
