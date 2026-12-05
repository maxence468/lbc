from email.utils import parsedate_to_datetime
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import argparse
import hashlib
from statistics import median, quantiles
from typing import NamedTuple
import json
import math
from collections import deque
import os
import re
import sqlite3
import shutil
import subprocess
from functools import lru_cache
import sys
import time
import unicodedata
from contextlib import closing
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
SITE = "https://www.leboncoin.fr"
AD_PATH = re.compile(r"/ad/[^/]+/(\d+)/?")
MODEL = re.compile(r"\b(rtx|gtx|rx)\s*(\d{4})(?!\d)(?:\s*[- ]?\s*(ti(?:\s*super)?|super|xtx?|gre))?\b", re.I)
MONEY = r"((?:\d{1,3}(?:[ .]\d{3})+|\d+)(?:[.,]\d{1,2})?)"
PRICE = re.compile(MONEY + r"\s*€")


def euro_amount(value):
    value = value.replace(" ", "")
    if "," in value:
        return Decimal(value.replace(".", "").replace(",", "."))
    if re.search(r"\.\d{1,2}$", value):
        whole, fraction = value.rsplit(".", 1)
        return Decimal(whole.replace(".", "") + "." + fraction)
    return Decimal(value.replace(".", ""))
EXCLUDED = re.compile(
    r"\b("
    r"boite (?:seule|vide)|emballage seul|vendu[e]?|waterblock|backplate|"
    r"ordinateur portable|laptop|portable|lot de|je recherche|je cherche)\b|^boite\b"
)


class Ad(NamedTuple):
    title: str
    price: Decimal
    link: str
    details: str
    city: str = ""
    shipping: str = ""
    buyer_fee: Decimal | None = None

    latitude: float | None = None
    longitude: float | None = None
    postage: Decimal | None = None
    seller: str = ""
    published: int | None = None
    photos: tuple = ()
    photo_model: str = ""
    sold: bool = False
    wanted: bool = False


ARTICLE_SOLD = re.compile(r"\barticle\s+(?:(?:est|deja)\s+)*vendu\b(?!\s+(?:avec|sans|dans|pour|en|par|a|separement)\b)")


def sold_badge(text):
    value = normalize(text).strip(" .*!:#\t\r\n")
    return value in {"vendu", "vendue"} or bool(ARTICLE_SOLD.search(value))


def number(value, lower, upper):
    try:
        n = float(value)
    except (ValueError, TypeError):
        return None
    return n if lower <= n <= upper else None


LYON = (45.7578, 4.8320)
DEFAULT_PICKUP_AREA = (*LYON, 30)
PICKUP = r"(?:remise? (?:en )?mains? propres?|(?:en )?mains? propres?|retrait(?: sur place)?|a (?:retirer|recuperer|venir chercher) sur place|a venir chercher|a recuperer|sur place)"


def delivery_mode(ad):
    text = normalize(ad.title + " " + ad.details).replace("’", "'")
    no_shipping = re.search(r"\b(?:(?:pas|plus|aucun[e]?|sans)\s+(?:d[' ]|de )?(?:envoi|expedition|livraison)|"
                            r"(?:envoi|expedition|livraison)\s+(?:impossible|refuse[e]?|non disponible)|"
                            r"(?:je )?n.envoie (?:pas|plus))\b", text)
    only = r"(?:uniquement|seulement|exclusivement|obligatoire)"
    exclusive = re.search(r"\b(?:" + only + r"\s+(?:en )?" + PICKUP + "|" + PICKUP + r"\s+" + only + r")\b", text)
    if no_shipping or exclusive:
        return "retrait uniquement"
    if re.search(r"\b(?:envoi|expedition|livraison)\s+(?:aussi |egalement )?(?:possible|acceptee?|disponible)|"
                 r"\bou (?:par )?(?:envoi|expedition|livraison)\b", text):
        return "livraison possible"
    if ad.shipping:
        return ad.shipping
    return "retrait uniquement" if re.search(r"\b" + PICKUP + r"\b", text) else ""


def within_radius(ad, area):
    if not area:
        return True
    lat, lon, km = area
    if ad.latitude is None or ad.longitude is None:
        return (lat, lon) == LYON and bool(re.fullmatch(r"lyon(?:\s+\d{1,2}(?:er|e|eme)?(?: arrondissement)?)?", normalize(ad.city).strip()))
    a, b = map(math.radians, (lat, ad.latitude))
    arc = math.sin((b-a)/2)**2 + math.cos(a)*math.cos(b)*math.sin(math.radians(ad.longitude-lon)/2)**2
    return 12742 * math.asin(math.sqrt(min(1, arc))) <= km


MEMORY_UNIT = r"g(?:io|ib|o|b)?\b"
VIDEO_LABEL = r"(?:vram|memoire (?:video|graphique|dediee))"


def memory_claims(text, model):
    # Exiger un modèle adjacent ou une mention explicite de mémoire vidéo.
    capacity = r"(2|3|4|6|8|10|11|12|16|20|24|32|48|72|96)\s*" + MEMORY_UNIT
    reference = r"\b" + r"\s*".join(model.split()[1:]) + r"\s*[-,:/(]?\s*"
    found = set(re.findall(reference + capacity + r"(?!\s*(?:de )?(?:ram|ddr[345]))", text, re.I))
    found.update(re.findall(r"\b" + VIDEO_LABEL + r"\s*[:=]?\s*" + capacity, text, re.I))
    found.update(re.findall(capacity + r"\s*(?:de\s+)?(?:gddr|" + VIDEO_LABEL + ")", text, re.I))
    return {int(n) for n in found}


def video_memory(text, model):
    found = memory_claims(text, model)
    return found.pop() if len(found) == 1 else 0


class PageError(Exception):
    pass


class ResultsTimeout(PageError):
    pass


class BrowserFailure(PageError):
    pass


def normalize(value):
    return "".join(
        char for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    )


WORKSTATION = re.compile(
    r"\b(?:rtx\s*pro\s*(?:4000|5000|6000)|rtx\s*a(?:2000|5000|6000)|"
    r"rtx\s*(?:2000|4000|4500|5000|6000)\s+(?:sff\s+)?ada|quadro\s+rtx\s*6000|titan\s+rtx)\b", re.I)


def workstation_name(match):
    words = match.group().lower().replace("sff", "")
    words = re.sub(r"(rtx|pro)(?=[a-z0-9])", r"\1 ", words)
    return " ".join(words.split())


def model_names(value):
    professional = {workstation_name(m) for m in WORKSTATION.finditer(value)}
    value = WORKSTATION.sub(" ", value)
    names = {
        f"{match[1].lower()} {match[2]}" + (" " + " ".join(match[3].lower().split()) if match[3] else "")
        for match in MODEL.finditer(value)
    }

    # Les numéros nus ne sont retenus que dans les familles de GPU connues.
    remaining = MODEL.sub(" ", value.lower())
    # Les numéros de gamme des PC se confondent parfois avec ceux des GPU.
    remaining = re.sub(r"\b(?:opti[\s-]*plex|precision|latitude|inspiron|vostro)\s*[-:]?\s*(?:(?:sff|micro|mt|tower)\s+)?\d{4}\b", " ", remaining)
    aliases = re.compile(r"(?<![\w-])((?:90[67]0|[2345]0[56789]0|16[56]0|10[5678]0|[5679][56789]00))\s*(ti(?:\s*super)?|super|xtx?|gre)?\b", re.I)
    for m in aliases.finditer(remaining):
        prefix = remaining[max(0, m.start()-20):m.start()]
        if re.search(r"(?:ryzen\s*[3579]?|i[3579]|ddr[345]?|ram|cpu)\s*[-:]?\s*$", prefix):
            continue
        if re.match(r"\s*(?:mhz|mt/s|euros?|€|go|gb|watt)", remaining[m.end():]):
            continue
        number, suffix = m.groups()
        family = "rx" if number.endswith("00") or number in {"9060", "9070"} else "gtx" if number.startswith("1") else "rtx"
        names.add(f"{family} {number}" + (" " + suffix.lower().replace("tisuper","ti super") if suffix else ""))
    return professional | names


def ad_link(href):
    url = urlsplit(urljoin(SITE, href))
    match = AD_PATH.fullmatch(url.path)
    if url.scheme == "https" and url.netloc in {"www.leboncoin.fr", "leboncoin.fr"} and match:
        return match[1], SITE + url.path
    return None


class SearchPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = {}
        self.link = None
        self.marker = None
        self.heading = []
        self.chunks = []
        self.next_data = None
        self.in_next_data = False
        self.sold_ids = set()
        self.article_ids = None
        self.article_sold = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article":
            self.article_ids = set()
            self.article_sold = False
        if tag == "script" and attrs.get("id") == "__NEXT_DATA__":
            self.in_next_data = True
        if tag == "a":
            self.link = ad_link(attrs.get("href") or "")
            if self.link and self.article_ids is not None:
                self.article_ids.add(self.link[0])
            self.chunks = []
            self.heading = []
            self.marker = None
        elif self.link and (tag in {"h2", "h3", "h4"} or attrs.get("data-qa-id") == "aditem_title"):
            self.marker = tag
        if self.link or self.article_ids is not None:
            for name in ("aria-label", "title"):
                if attrs.get(name):
                    self.note_badge(attrs[name])

    def note_badge(self, text):
        if sold_badge(text):
            if self.link:
                self.sold_ids.add(self.link[0])
            elif self.article_ids is not None:
                self.article_sold = True

    def handle_data(self, data):
        if self.link or self.article_ids is not None:
            self.note_badge(data)
        if self.in_next_data:
            self.next_data = (self.next_data or "") + data
        if self.link and data.strip():
            self.chunks.append(data.strip())
            if self.marker:
                self.heading.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "article" and self.article_ids is not None:
            if self.article_sold and len(self.article_ids) == 1:
                self.sold_ids.update(self.article_ids)
            self.article_ids = None
        if tag == "script":
            self.in_next_data = False
        if tag == self.marker:
            self.marker = None
        if tag != "a" or not self.link:
            return
        ad_id, url = self.link
        chunks = [" ".join(chunk.split()) for chunk in self.chunks]
        title = " ".join(self.heading) or next((chunk for chunk in chunks if model_names(chunk)), "")
        all_text = " ".join(chunks)
        labeled = {euro_amount(match[1]) for match in
                   re.finditer(r"\bprix\s*:\s*" + PRICE.pattern, all_text, re.I)}
        amounts = {euro_amount(match[1]) for chunk in chunks if (match := PRICE.fullmatch(chunk))}
        prices = labeled or amounts
        price = prices.pop() if len(prices) == 1 else None
        if title and price:
            self.cards[ad_id] = Ad(title, price, url, all_text)
        self.link = None


def read_ads(html):
    page = SearchPage()
    page.feed(html)
    for ad_id in page.sold_ids & page.cards.keys():
        page.cards[ad_id] = page.cards[ad_id]._replace(sold=True)
    if page.next_data:
        try:
            props = json.loads(page.next_data).get("props", {}).get("pageProps", {})
            items = (props.get("searchData") or {}).get("ads")
        except (ValueError, AttributeError):
            items = None
        if isinstance(items, list):
            structured = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                link = ad_link(str(item.get("url") or ""))
                prices = item.get("price")
                title = item.get("subject")
                if link and (link[0] in page.sold_ids or item.get("is_sold") is True
                             or str(item.get("status", "")).lower() == "sold"):
                    structured[link[0]] = Ad(str(title or ""), Decimal(0), link[1], "", sold=True)
                    continue
                if link and isinstance(title, str) and isinstance(prices, list) and prices:
                    if type(prices[0]) in {int, float} and Decimal(str(prices[0])).is_finite():
                        ad_id, url = link
                        location = item.get("location") or {}
                        delivery = item.get("delivery") or {}
                        shipping = delivery.get("shippable") if isinstance(delivery, dict) else None
                        attrs = {entry.get("key"): entry.get("value") for entry in item.get("attributes") or [] if isinstance(entry, dict)}
                        method = attrs.get("shipping_type")
                        shipping_label = {True: "livraison possible", False: "retrait uniquement"}.get(shipping, "")
                        if method == "face_to_face":
                            shipping_label = "remise en main propre"
                        elif method in {"mondial_relay", "colissimo", "shop2shop", "relais_colis"}:
                            shipping_label = "livraison " + method.replace("_", " ")
                        body = str(item.get("body") or "")
                        if attrs.get("computer_type") == "laptop":
                            body += " · ordinateur portable"
                        fee = (item.get("buyer_fee") or {}).get("amount")
                        structured[ad_id] = Ad(title, Decimal(str(prices[0])), url, body,
                            location.get("city") or "", shipping_label,
                            Decimal(fee) / 100 if type(fee) is int and fee >= 0 else None,
                            number(location.get("lat"), -90, 90), number(location.get("lng"), -180, 180),
                            Decimal(item["shipping_cost_cents"]) / 100 if type(item.get("shipping_cost_cents")) is int and item["shipping_cost_cents"] >= 0 else None,
                            str((item.get("owner") or {}).get("user_id") or (item.get("owner") or {}).get("store_id") or ""),
                            publication_time(item.get("first_publication_date")),
                            photo_urls(item.get("images") or {}), wanted=item.get("ad_type") == "demand")
            if structured or not items:
                return structured
    if page.cards or "aucune annonce ne correspond" in normalize(html):
        return page.cards
    raise PageError("Aucune annonce lisible. Vérifie que le lien ouvre bien les résultats dans ton navigateur.")


def photo_urls(images):
    urls = images.get("urls_large") or images.get("urls") or []
    return tuple(dict.fromkeys(u for u in urls if isinstance(u, str)
                 and urlsplit(u).scheme == "https" and urlsplit(u).netloc == "img.leboncoin.fr"))


@lru_cache(maxsize=1)
def ocr_engine():
    engine = shutil.which("tesseract")
    if not engine:
        print("Lecture photo inactive : Tesseract manque.", file=sys.stderr)
    return engine


def read_photo(page, url, engine):
    response = page.request.get(url, timeout=5000, max_redirects=0)
    try:
        if response.status != 200:
            raise OSError(f"photo HTTP {response.status}")
        raw = response.body()
        if len(raw) > 8_000_000:
            return set()
        result = subprocess.run([engine, "stdin", "stdout", "-l", "eng", "--psm", "11"],
                                input=raw, capture_output=True, timeout=8, check=True)
    finally:
        response.dispose()
    return photo_models(result.stdout.decode("utf8", "replace"))


def photo_models(ocr_text):
    text = normalize(ocr_text)
    names = {m for match in MODEL.finditer(WORKSTATION.sub(" ", text)) for m in model_names(match.group())}
    names.update(workstation_name(m) for m in WORKSTATION.finditer(text))
    if re.search(r"\bgpu[ -]?z\b", text) or ("graphics card" in text and "device id" in text):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for i, line in enumerate(lines):
            field = re.fullmatch(r"(?:gpu\s+)?(?:name|nom)\b\s*[:|=-]?\s*(.*)", line)
            if not field:
                continue
            value = field[1] or (lines[i+1] if i+1 < len(lines) else "")
            if re.fullmatch(r"(?:(?:nvidia|geforce|amd|radeon)\s+)*\d{4}(?:\s*(?:ti(?:\s*super)?|super|xtx?|gre))?(?:\s+\d+\s*(?:go|gb))?", value):
                names.update(model_names(value))
    return {f"{m} {video_memory(text,m)}go" if video_memory(text,m) else m for m in names}


def inspect_photos(page, state, ads):
    engine = ocr_engine()
    if not engine:
        return ads
    from playwright.sync_api import Error as BrowserError
    remaining = 3
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS photo_cache(url TEXT PRIMARY KEY, models TEXT, expires INTEGER)")
        if "version" not in {row[1] for row in db.execute("PRAGMA table_info(photo_cache)")}:
            db.execute("ALTER TABLE photo_cache ADD COLUMN version INTEGER DEFAULT 1")
        now = int(time.time())
        for key, ad in list(ads.items()):
            if not ad.photos or classify(ad)[1] != "GPU non identifié":
                continue
            if "/ordinateurs/" not in ad.link and not re.search(r"\b(pc|tour|ordinateur)\b", normalize(ad.title)):
                continue
            models = set()
            for url in ad.photos:
                row = db.execute("SELECT models FROM photo_cache WHERE url=? AND expires>? AND (version=2 OR models!='[]')", (url,now)).fetchone()
                if row:
                    models.update(json.loads(row[0]))
                    continue
                if remaining <= 0:
                    continue
                remaining -= 1
                try:
                    found = read_photo(page,url,engine)
                    expires = now + 30*86400
                except (OSError, BrowserError, subprocess.SubprocessError):
                    found, expires = set(), now + 3600
                db.execute("INSERT OR REPLACE INTO photo_cache(url,models,expires,version) VALUES (?,?,?,2)", (url,json.dumps(sorted(found)),expires))
                models.update(found)
            if len(models) == 1:
                ads[key] = ad._replace(photo_model=models.pop())
    return ads


class ServerPause(ConnectionError):
    def __init__(self, status, seconds):
        self.status = status
        self.seconds = seconds
        super().__init__(f"HTTP {status}, attente de {seconds} s avant la prochaine lecture")


def retry_after(value):
    if not value:
        return None
    if re.fullmatch(r"[0-9]{1,10}", value.strip()):
        return int(value)
    try:
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class SearchReader:
    """Partage la cadence des pages entre le service, le diagnostic et les redémarrages."""
    def __init__(self, state, spacing):
        self.state = state
        self.spacing = spacing
        with closing(sqlite3.connect(state, timeout=30)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS search_clock (id INTEGER PRIMARY KEY, next_read REAL)")
            db.execute("INSERT OR IGNORE INTO search_clock VALUES (1,0)")

    def __call__(self, page, url):
        while True:
            with closing(sqlite3.connect(self.state, timeout=30)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                wait = db.execute("SELECT next_read FROM search_clock WHERE id=1").fetchone()[0] - now
                if wait <= 0:
                    db.execute("UPDATE search_clock SET next_read=? WHERE id=1", (now+self.spacing,))
                    break
            time.sleep(min(wait, 60))
        try:
            return fetch(page, url)
        except ServerPause as error:
            with closing(sqlite3.connect(self.state, timeout=30)) as db, db:
                db.execute("UPDATE search_clock SET next_read=max(next_read,?) WHERE id=1",
                           (time.time()+error.seconds,))
            raise


def fetch(page, url):
    from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=25_000)
    except BrowserTimeout as error:
        raise ConnectionError("La recherche a mis trop longtemps à répondre.") from error
    except BrowserError as error:
        network_errors = ("ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED",
                          "ERR_CONNECTION_RESET", "ERR_CONNECTION_TIMED_OUT",
                          "ERR_NETWORK_CHANGED", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_REFUSED")
        if any(code in str(error) for code in network_errors):
            raise ConnectionError("Le navigateur a perdu la connexion à Leboncoin.") from error
        raise
    if response is None:
        raise PageError("Le navigateur n’a reçu aucune réponse.")
    if response.status == 403:
        raise ServerPause(403, max(3600, retry_after(response.headers.get("retry-after")) or 0))
    if response.status in (429, 503):
        delay = retry_after(response.headers.get("retry-after"))
        if delay is not None or response.status == 429:
            raise ServerPause(response.status, max(1, delay if delay is not None else 900))
    if response.status >= 500:
        raise ConnectionError(f"Leboncoin a répondu HTTP {response.status}.")
    if response.status >= 400:
        raise PageError(f"Leboncoin a répondu HTTP {response.status}.")
    # Un lien peut apparaître avant son prix ; les résultats JSON peuvent aussi
    # arriver sans lien visible. Attendre les données que lit réellement le bot.
    deadline = time.monotonic() + 25
    while True:
        try:
            return read_ads(page.content())
        except PageError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                params = dict(parse_qsl(urlsplit(url).query))
                raise ResultsTimeout(f"Résultats illisibles après 25 s pour « {params.get('text') or 'ordinateurs'} », "
                                     f"page {params.get('page','1')} (HTTP {response.status}).") from None
            time.sleep(min(1, remaining))


TITLE_HS = re.compile(r"(?<![a-z])h[.\s_-]*s(?![a-z])|\bhors[ -]+service\b", re.I)

FAULT = re.compile(r"\b(?:hs|hors service|pour (?:les )?pieces|defectueu\w*|en panne|ne fonctionne (?:plus|pas))\b")
OTHER_PART = re.compile(r"\b(carte mere|alimentation|processeur|disque dur|ssd|boitier|ancien pc|ancien ordinateur)\s*(?:(?:est|etait|semble|tombe[e]?|a fini)\s+)*[:=-]?\s*$")
WORKING = re.compile(r"\b(?:fonctionne (?:bien|parfaitement)|fonctionnel(?:le)?|testee? (?:et |ok)|en parfait etat de marche)\b")


def condition(ad, kind):
    uncertain = False
    for fragment in (ad.title, ad.details):
        text = normalize(fragment)
        for match in FAULT.finditer(text):
            before = re.split(r"[.;!?\n]", text[:match.start()])[-1]
            if re.search(r"\b(?:pas|jamais|ni)\s+(?:ete\s+)?$", before):
                continue
            part = OTHER_PART.search(before)
            if part:
                if kind == "GPU" or re.search(r"\b(?:ancien(?:ne)?|precedent(?:e)?)\b", before[max(0,part.start()-14):]):
                    continue
                uncertain = True
                continue
            if re.search(r"\b(?:peut etre|possiblement|probablement|semble|possiblement en)\s*$", before) or text[match.end():].lstrip().startswith("?"):
                uncertain = True
            elif (re.search(r"(?:\b(?:gpu|carte(?: graphique)?|tour|pc|elle)|\d{4}(?:\s*(?:ti|super|xt))?)\s*(?:est\s*)?[:=-]?\s*$", before)
                  or match.group().startswith("pour ") or text.strip() == match.group()):
                return "défectueux"
            else:
                uncertain = True
    if uncertain or UNTESTED.search(normalize(ad.title + " " + ad.details)):
        return "à vérifier"
    return "sans défaut signalé"


# Cartes de bureau retenues pour les conteneurs Salad (catalogue du 24/11/2026).
SALAD_VRAM = {
    "rtx 3060": 12, "rtx 3080": 12, "rtx 3080 ti": 12,
    "rtx 4070": 12, "rtx 4070 super": 12, "rtx 4070 ti": 12,
    "rtx 5070": 12, "rtx a2000": 12,
    "rtx 3090": 24, "rtx 3090 ti": 24, "rtx 4060 ti": 16,
    "rtx 4070 ti super": 16, "rtx 4080": 16, "rtx 4080 super": 16,
    "rtx 4090": 24, "rtx 5060 ti": 16, "rtx 5070 ti": 16,
    "rtx 5080": 16, "rtx 5090": 32,
    "rx 7800 xt": 16, "rx 7900 xt": 20, "rx 7900 xtx": 24,
    "rx 9060 xt": 16, "rx 9070 xt": 16,
    "rtx a5000": 24, "rtx a6000": 48, "quadro rtx 6000": 24, "titan rtx": 24,
    "rtx 2000 ada": 16, "rtx 4000 ada": 20, "rtx 4500 ada": 24,
    "rtx 5000 ada": 32, "rtx 6000 ada": 48, "rtx pro 4000": 24,
    "rtx pro 5000": 48, "rtx pro 6000": 96,
}
DUAL_CAPACITY = {"rtx 3060", "rtx 3080", "rtx a2000", "rtx 4060 ti", "rtx 5060 ti", "rx 9060 xt"}


def offers_trade(text):
    text = text.replace("’", "'")
    text = re.sub(r"\b(?:pas interesse[e]? par|je refuse|je n.accepte pas) (?:un |les |d.)?echanges?\b", " ", text)
    text = re.sub(r"\b(?:(?:pas|plus|aucune?)\s+(?:d'|de\s+)?|sans |refuse (?:les |tout )?)echanges?\b|"
                  r"\bechanges?\s*[:=-]?\s*(?:refuses?|impossibles?|non acceptes?|non)\b", " ", text)
    return bool(re.search(r"\b(?:echang(?:e|es|er|erais)|troc\w*|swap|trade|contre (?:une? |deux )?(?:pc|rtx|gtx|rx|carte graphique|console|ps5))\b", text))


def salad_memory(ad, model, kind):
    expected = SALAD_VRAM.get(model)
    fragments = (ad.title, ad.details, ad.photo_model)
    claims = set().union(*(memory_claims(normalize(fragment), model) for fragment in fragments))
    if model == "rtx pro 5000":
        return next(iter(claims)) if claims in ({48}, {72}) else 0
    if not expected or (claims and claims != {expected}):
        return 0
    if model in DUAL_CAPACITY:
        if claims != {expected}:
            return 0
        if kind == "PC":
            text = normalize(" ".join(fragments))
            amount = str(expected) + r"\s*" + MEMORY_UNIT
            explicit = re.search(VIDEO_LABEL + r"\s*[:=]?\s*" + amount + "|" + amount + r"\s*(?:de )?(?:gddr|" + VIDEO_LABEL + ")", text)
            gpu_line = re.search(r"(?:carte graphique|gpu)\s*[:=-]?\s*(?:(?:nvidia|geforce|amd|radeon)\s+)*(?:(?:rtx|rx)\s*)?"
                                 + r"\s*".join(model.split()[1:]) + r"\s*[-:(]?\s*" + amount + r"(?!\s*(?:de )?(?:ram|ddr))", text)
            # "4060 Ti 16G / 32 Go DDR4" distingue les deux capacités.
            system_ram = pc_specs(text)[1]
            separate_ram = system_ram > 0 and system_ram != expected
            if not (explicit or gpu_line or separate_ram or video_memory(ad.photo_model,model)==expected):
                return 0
    return expected


PCB = r"(?:p\.?\s*c\.?\s*b\.?|circuit imprime)"
MISSING_PCB = re.compile(
    r"\b(?:sans\s+(?:(?:le|son|aucun)\s+)?|pas de\s+)" + PCB + r"\b|\b" + PCB
    + r"\s+(?:(?:est|electronique)\s+)?(?:absent|manquant|retire|non (?:inclus|fourni)|vendu separement)\b")
BUYER_INTENT = re.compile(
    r"\b(?:je (?:re)?cherche|(?:je suis )?a la recherche (?:d['’]|de |du )|j['’]achete|cherche a acheter)"
    r"\s*(?:(?:une?|la|le|des)\s+)?(?:carte graphique|gpu|pc\b|rtx|gtx|rx|radeon|geforce|\d{4}\b|\d{4}(?:xt|ti))"
    r"|\bsi vous (?:en avez une?|avez (?:cette|une) carte) a vendre\b")


def classify(announcement):
    title, price, link, details = announcement[:4]
    title = normalize(title)
    text = title + " " + normalize(details)
    if announcement.sold or sold_badge(title) or sold_badge(details):
        return None, "article vendu"
    if announcement.wanted or BUYER_INTENT.search(text) or re.match(r"^\W*(?:recherche|cherche|achat|wtb)\b", title):
        return None, "demande d’achat"
    if MISSING_PCB.search(text):
        return None, "carte sans PCB"
    if TITLE_HS.search(title):
        return None, "matériel vendu signalé défectueux"
    if offers_trade(text):
        return None, "échange proposé"
    if price <= 1 or EXCLUDED.search(title):
        return None, "titre exclu ou prix symbolique"
    if re.search(r"\b(?:reserv[eé]e?|a reparer|pour pieces|ne demarre (?:plus|pas))\b", title) or re.search(
            r"\b(?:carte|pc|tour|gpu|annonce) (?:est |deja )?(?:vendu[e]?|reserve[e]?)\b(?!\s+(?:avec|sans|dans|pour|en|par|a)\b)", text):
        return None, "matériel indisponible ou à réparer"
    if re.search(r"\b(?:waterblock|backplate|ventilateurs? (?:de remplacement|pour)|kit de refroidissement|boite vide)\b", title):
        return None, "accessoire"
    if re.search(r"\b(sans (?:la |le )?(?:gpu|carte graphique|rtx|gtx|radeon)|(?:gpu|carte graphique) (?:non inclu[se]*|en option)|laptop|portable)\b", text):
        return None, "matériel exclu ou incomplet"
    if re.match(r"(?:ventilateur|support|boitier vide|alimentation|cable|radiateur|watercooling|ventirad|ecran|clavier)\b", title):
        return None, "matériel exclu ou incomplet"
    # Supprimer les références dont le vendeur explique explicitement l’autre rôle.
    def sold_context(fragment):
        return re.sub(r"\b(?:(?:je (?:suis )?passe|je suis passe[e]?|passage|upgrade) (?:sur|vers|a|au)|"
                      r"remplacee? par|(?:comparable|equivalent[e]?|similaire) a|"
                      r"(?:je viens d.acheter|j.ai achete))\s+[^.,;!\n]{0,18}?"
                      r"(?:rtx\s*|gtx\s*|rx\s*)?\d{4}(?:\s*(?:ti(?:\s*super)?|super|xtx?|gre))?\b",
                      " ", fragment)
    models = model_names(sold_context(title)) | model_names(sold_context(normalize(details)))
    if not models and announcement.photo_model:
        models = model_names(announcement.photo_model)
    if len(models) != 1:
        return None, "GPU ambigu" if models else "GPU non identifié"
    desktop = re.search(r"^pc\b|\b(pc (?:fixe|gamer|gaming|complet|bureau)|ordinateur|tour|unite centrale|ryzen|core i[3579]|i[3579]-\d)", title)
    kind = "PC" if desktop or "/ordinateurs/" in link else "GPU"
    if CARD_ONLY.search(text):
        kind = "GPU"
    if condition(announcement, kind) == "défectueux":
        return None, "matériel vendu signalé défectueux"
    model = models.pop()
    if model not in SALAD_VRAM or re.search(r"\b(?:4090|5090)\s*d(?:\s*v2)?\b|\b(?:mobile|max-q|notebook|egpu)\b", text):
        return None, "GPU hors sélection Salad"
    if not salad_memory(announcement, model, kind):
        return None, "VRAM dédiée insuffisante ou variante incertaine"
    return (kind, model), ""


def identify(announcement):
    return classify(announcement)[0]


CARD_ONLY = re.compile(r"prix (?:affiche )?(?:de |pour )?(?:la )?(?:carte(?: graphique)?|gpu) seul[e]?")
UNTESTED = re.compile(r"\b(non teste[es]*|pas teste[es]*|a tester|jamais teste[es]*)\b")


def pc_specs(text):
    text = normalize(text)
    cpu = re.search(r"\b(?:ryzen\s*[3579]\s*[- ]?\s*\d{4}[a-z0-9]*|(?:core\s*)?i[3579]\s*[- ]\s*\d{4,5}[a-z0-9]*)", text)
    ram = re.search(r"(?:\b(?:ram|memoire vive)\s*[:=]?\s*(\d+)\s*(?:go|gb)|(\d+)\s*(?:go|gb)\s*(?:de\s+)?(?:ram|ddr[345]))", text)
    drive = re.search(r"(?:ssd|nvme)\s*[:=]?\s*(\d+)\s*(to|tb|go|gb)|(\d+)\s*(to|tb|go|gb)\s*(?:ssd|nvme)", text)
    capacity = 0
    if drive:
        capacity = int(drive[1] or drive[3]) * (1000 if (drive[2] or drive[4]).startswith("t") else 1)
    return (re.sub(r"[-\s]+", " ", cpu[0]).removeprefix("core ").strip() if cpu else "",
            int(ram[1] or ram[2]) if ram else 0, capacity)


def search_pages(url, terms):
    parsed = urlsplit(url)
    original = dict(parse_qsl(parsed.query, keep_blank_values=True))
    original.pop("page", None)
    for term in dict.fromkeys([original.get("text", ""), *terms]):
        yield parsed._replace(query=urlencode(dict(original, text=term, sort="time", order="desc"))).geturl()
    category = dict(original, category="15", computer_type="desktop", sort="time", order="desc")
    category.pop("text", None)
    yield parsed._replace(query=urlencode(category)).geturl()


def load_config(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    url = urlsplit(data["recherche"])
    if url.scheme != "https" or url.netloc not in {"www.leboncoin.fr", "leboncoin.fr"} or url.path.rstrip("/") != "/recherche":
        raise ValueError("Renseigne l’URL complète d’une page de recherche Leboncoin.")
    interval = data["intervalle_secondes"]
    if type(interval) is not int or interval <= 0:
        raise ValueError("L’intervalle doit être un nombre entier positif en secondes.")
    thresholds = {}
    for kind, field in (("GPU", "prix_max_euros"), ("PC", "prix_max_pc_euros")):
        for model, price in data.get(field, {}).items():
            names = model_names(model)
            if len(names) != 1 or type(price) not in {int, float} or not 0 < price < float("inf"):
                raise ValueError(f"Seuil invalide pour {model}.")
            base = next(iter(names))
            memory = video_memory(normalize(model), base)
            thresholds[kind, f"{base} {memory}go" if memory else base] = Decimal(str(price))
    if not thresholds:
        raise ValueError("Renseigne au moins un modèle avec son prix maximum.")
    ntfy_url = data.get("ntfy_url") or ""
    if ntfy_url:
        endpoint = urlsplit(ntfy_url)
        if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or not endpoint.path.strip("/"):
            raise ValueError("L’adresse ntfy doit être une URL HTTPS qui inclut le nom du sujet.")
    terms = data.get("mots_cles_supplementaires", ["PC gamer", "RTX", "Radeon RX", "tour gaming"])
    depth = data.get("pages_par_recherche", 2)
    if not isinstance(terms, list) or not all(isinstance(t, str) and t.strip() for t in terms):
        raise ValueError("Liste de mots-clés invalide.")
    if type(depth) is not int or depth < 1:
        raise ValueError("Nombre de pages invalide.")
    budget = data.get("budget_total_euros")
    if budget is not None and (type(budget) not in (float, int) or not 0 < budget < float("inf")):
        raise ValueError("Le budget total doit être positif.")
    area = data.get("retrait_local")
    if area is not None:
        area = (number(area["latitude"], -90, 90), number(area["longitude"], -180, 180),
                number(area["rayon_km"], 0, 20040))
        if None in area:
            raise ValueError("Coordonnées ou rayon de retrait invalides.")
    else:
        area = DEFAULT_PICKUP_AREA
    spacing = data.get("delai_entre_pages_secondes", 60)
    if type(spacing) is not int or spacing < 1:
        raise ValueError("delai_entre_pages_secondes doit être un entier positif.")
    terms = [term for term in terms if normalize(term).strip() != "gtx"]
    return (list(dict.fromkeys(search_pages(url.geturl(), terms))), depth), interval, thresholds, ntfy_url, Decimal(str(budget)) if budget else None, area, spacing


def notify(title, price, url, limit, ntfy_url, priority=3):
    message = f"{title} | {price} € hors frais éventuels (maximum {limit} €)"
    if ntfy_url:
        publish(ntfy_url, "Nouvelle annonce Leboncoin", f"{message}\n{url}", url, priority)
    print(f"Alerte · {message}\n   {url}", flush=True)
    if sys.platform == "win32":
        import winsound
        try:
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except RuntimeError:
            pass


def publish(endpoint, title, text, link=None, priority=3):
    headers = {"Content-Type": "text/plain; charset=utf-8", "Title": title}
    headers["Priority"] = str(priority)
    if link:
        headers["Click"] = link
    if token := os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(endpoint, data=text.encode(), headers=headers), timeout=10):
        pass


def listing_key(db, ad_id, ad):
    # Identité conservatrice : deux vendeurs ou deux descriptions distinctes restent séparés.
    if not ad.seller or len(ad.details.strip()) < 40 or not ad_id.isdecimal():
        return ad_id, ""
    signature = hashlib.sha256(json.dumps([ad.seller, normalize(ad.city), normalize(ad.title),
        " ".join(PRICE.sub("<prix>", normalize(ad.details)).split())], ensure_ascii=False).encode()).hexdigest()
    row = db.execute("SELECT original, latest, price, previous FROM relists WHERE signature=?", (signature,)).fetchone()
    if not row:
        db.execute("INSERT INTO relists VALUES (?,?,?,?,NULL)", (signature, ad_id, ad_id, str(ad.price)))
        return ad_id, ""
    original, latest, price, previous = row
    if int(ad_id) < int(latest):
        return None, "ancienne publication"
    if ad_id != latest:
        previous = price
    db.execute("UPDATE relists SET latest=?,price=?,previous=? WHERE signature=?", (ad_id,str(ad.price),previous,signature))
    return original, f"republication probable · précédemment {previous} €" if previous else ""


def migrate_priority(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(pending)")}
    if "salad_checked" not in columns:
        db.execute("ALTER TABLE pending ADD COLUMN salad_checked INTEGER DEFAULT 0")
        db.execute("DELETE FROM pending WHERE salad_checked=0")
    if "pickup_checked" not in columns:
        db.execute("ALTER TABLE pending ADD COLUMN pickup_checked INTEGER DEFAULT 0")
        db.execute("DELETE FROM pending WHERE pickup_checked=0")
    if "priority" not in columns:
        db.execute("ALTER TABLE pending ADD COLUMN priority INTEGER NOT NULL DEFAULT 3")
    if "verified_at" not in columns:
        db.execute("ALTER TABLE pending ADD COLUMN verified_at INTEGER")
    db.execute("DELETE FROM pending WHERE verified_at IS NULL OR verified_at<?", (int(time.time())-86400,))


def retry_notifications(state, endpoint):
    with closing(sqlite3.connect(state, timeout=30)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pending'").fetchone():
            return
        while True:
            with db:
                db.execute("BEGIN IMMEDIATE")
                migrate_priority(db)
                row = db.execute("SELECT id,title,price,link,cap,total,remote,priority FROM pending WHERE retry<=? ORDER BY priority DESC,rowid LIMIT 1", (int(time.time()),)).fetchone()
                if not row:
                    return
                key, title, price, link, cap, total, remote, priority = row
                if TITLE_HS.search(title) or sold_badge(title):
                    db.execute("DELETE FROM pending WHERE id=?", (key,))
                    continue
                try:
                    if remote and not endpoint:
                        raise ConnectionError("Sujet ntfy absent")
                    notify(f"{title} · alerte le {clock_label(int(time.time()))}", Decimal(price), link, Decimal(cap), endpoint if remote else "", priority)
                except OSError as error:
                    db.execute("UPDATE pending SET retry=? WHERE id=?", (int(time.time())+60,key))
                    print(f"Alerte conservée pour un nouvel essai ({type(error).__name__}).", file=sys.stderr)
                    return
                db.execute("UPDATE offers SET alerted=? WHERE id=?", (total,key))
                db.execute("DELETE FROM pending WHERE id=?", (key,))


def publication_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo("Europe/Paris"))
        return int(stamp.timestamp())
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None


def actual_price(ad):
    text = normalize(ad.title + " " + ad.details)
    money = MONEY + r"\s*(?:€|euros?\b)"
    whole = r"(?:tour complete|pc complet|ordinateur complet|prix total|prix de la tour|prix du pc)"
    explicit = re.findall(r"\b" + whole + r"\s*(?:(?:est de|est a|est|a|de|au prix de)\s+)?[:=–-]?\s*" + money, text)
    explicit += re.findall(money + r"\s+pour (?:la |le |l.)?" + whole, text)
    totals = {euro_amount(n) for n in explicit}
    payment_text = re.sub(r"\b(?:sans|aucun|pas d[’'])\s*(?:acompte|arrhes)\b", "", text)
    bait = re.search(r"\b(?:acompte|arrhes|par mois|mensualite|a partir de|faire (?:une )?offre|proposez (?:un |votre )?prix|prix (?:fictif|symbolique|indicatif|non representatif)|prix par (?:piece|unite))\b|/\s*mois\b", payment_text)
    if len(totals) > 1:
        return None, "plusieurs prix totaux possibles"
    if totals:
        amount = totals.pop()
        if amount != ad.price:
            return ad._replace(price=amount, buyer_fee=None), f"prix affiché {ad.price} €, prix total annoncé {amount} €"
    elif bait:
        return None, "prix d’appel ou paiement partiel, total à vérifier"
    return ad, ""


def clock_label(stamp):
    return time.strftime("%d/%m %H:%M", time.localtime(stamp))


def review_history(state, stats):
    if not state.exists():
        print("Aucun passage enregistré.")
        return
    with closing(sqlite3.connect(state)) as db:
        table = "discovery" if stats else "deals"
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            print("Aucune donnée enregistrée depuis la mise à jour.")
            return
        if not stats:
            rows = db.execute("SELECT found,label,price,link FROM deals WHERE found>=? ORDER BY found DESC,rowid DESC", (int(time.time())-86400,)).fetchall()
            print(f"{len(rows)} bon(s) plan(s) repéré(s) sur 24 h.")
            for found,label,price,link in rows:
                print(f"{clock_label(found)} · {price} € · {label}\n{link}")
            return
        groups = {}
        for source,first,good,lag in db.execute("""SELECT source,first_source,
                EXISTS(SELECT 1 FROM deals WHERE listing_id=discovery.id),
                CASE WHEN published<=found THEN found-published END FROM discovery WHERE found>=?""", (int(time.time())-7*86400,)):
            counts = groups.setdefault(source,[0,0,[],0])
            counts[3] += first * good
            counts[0] += first
            counts[1] += 1-first
            if lag is not None:
                counts[2].append(lag)
        print("Recherches sur 7 jours · premières découvertes / annonces déjà trouvées ailleurs")
        for source,(first,duplicates,lags,good) in sorted(groups.items(), key=lambda pair:-pair[1][0]):
            delay = f"{median(lags)/60:.1f} min" if lags else "inconnu"
            print(f"{source} · {first} premières (dont {good} bons plans) / {duplicates} doublons · délai médian {delay} ({len(lags)} datées)")


def explain(state):
    if state.exists():
        with closing(sqlite3.connect(state)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='report'").fetchone():
                reasons = db.execute("SELECT title,reason,link FROM report ORDER BY reason,title").fetchall()
                print(f"Dernier passage terminé : {len(reasons)} annonce(s) écartée(s).")
                for title, reason, link in reasons:
                    print(f"{reason} · {title} · {link}")
                return
    print("Aucun passage terminé enregistré.")


SALES_SCHEMA = """CREATE TABLE IF NOT EXISTS sales(source TEXT, sale_id TEXT, variant TEXT,
                  sold INTEGER, cents INTEGER, PRIMARY KEY(source,sale_id))"""


def import_sales(state, path):
    records = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    if not isinstance(records, list):
        raise ValueError("Le fichier de ventes doit contenir une liste JSON.")
    with closing(sqlite3.connect(state,timeout=30)) as db, db:
        db.execute(SALES_SCHEMA)
        for i, record in enumerate(records, 1):
            try:
                model, = model_names(record["gpu"])
                memory = record["vram_go"]
                source, sale_id = record["source"].strip(), record["id"].strip()
                price = Decimal(str(record["prix_paye_eur"]))
                sold = datetime.strptime(record["date"], "%Y-%m-%d")
                if (not source or not sale_id or type(memory) is not int or not 1 <= memory <= 128
                        or not price.is_finite() or not 0 < price <= 100000 or price*100 != int(price*100)
                        or sold.date() > datetime.now().date()):
                    raise ValueError()
                db.execute("INSERT OR REPLACE INTO sales VALUES (?,?,?,?,?)",
                           (source,sale_id,f"{model} {memory}go",int(sold.timestamp()),int(price*100)))
            except (TypeError, KeyError, ValueError, ArithmeticError, AttributeError) as error:
                raise ValueError(f"Vente invalide à la ligne {i}.") from error
    print(f"{len(records)} vente(s) importée(s) ou actualisée(s).")


def handle_results(state, ads, thresholds, ntfy_url, budget=None, area=None, report=None, source="recherche"):
    if report is None:
        report = {}
    with closing(sqlite3.connect(state, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS offers (id TEXT PRIMARY KEY, kind TEXT, model TEXT, cents INTEGER, observed INTEGER, alerted INTEGER)")
        db.execute("CREATE INDEX IF NOT EXISTS comparable ON offers(kind, model, observed)")
        db.execute("CREATE TABLE IF NOT EXISTS hardware (id TEXT PRIMARY KEY, cpu TEXT, ram INTEGER, ssd INTEGER)")
        db.execute(SALES_SCHEMA)
        now = int(time.time())
        cutoff = now - 30 * 86400
        db.execute("CREATE TABLE IF NOT EXISTS relists(signature TEXT PRIMARY KEY,original TEXT,latest TEXT,price TEXT,previous TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY,title TEXT,price TEXT,link TEXT,cap TEXT,total INTEGER,remote INTEGER,retry INTEGER)")
        db.execute("""CREATE TABLE IF NOT EXISTS discovery(id TEXT,source TEXT,found INTEGER,published INTEGER,
                   first_source INTEGER, PRIMARY KEY(id,source))""")
        db.execute("CREATE TABLE IF NOT EXISTS deals(id TEXT,total INTEGER,found INTEGER,label TEXT,price TEXT,link TEXT,listing_id TEXT,PRIMARY KEY(id,total))")
        db.execute("CREATE INDEX IF NOT EXISTS deals_listing ON deals(listing_id)")
        db.execute("""CREATE TABLE IF NOT EXISTS current_deals(
            id TEXT PRIMARY KEY, listing_id TEXT, kind TEXT, model TEXT, title TEXT, detail TEXT,
            price_cents INTEGER, total INTEGER, found INTEGER, seen INTEGER, link TEXT)""")
        db.execute("DELETE FROM current_deals WHERE seen<?", (now-86400,))
        migrate_priority(db)
        db.execute("CREATE TABLE IF NOT EXISTS uncertain_offers(id TEXT PRIMARY KEY)")
        candidates = {}
        accepted = set()
        for ad_id, ad in ads.items():
            db.execute("""INSERT OR IGNORE INTO discovery SELECT ?,?,?,?,NOT EXISTS
                       (SELECT 1 FROM discovery WHERE id=?)""",(ad_id,source,now,ad.published,ad_id))
            listing_id = ad_id
            original = ad
            ad, price_note = actual_price(ad)
            if ad is None:
                report[original.link] = (original.title, price_note)
                key = db.execute("SELECT original FROM relists WHERE latest=?", (ad_id,)).fetchone()
                canonical = key[0] if key else ad_id
                db.execute("DELETE FROM offers WHERE id=?", (canonical,))
                db.execute("DELETE FROM pending WHERE id=?", (canonical,))
                continue
            identity, why = classify(ad)
            report.pop(ad.link, None)
            if not identity:
                # Une ancienne republication ne doit pas invalider sa remplaçante.
                old_key = db.execute("SELECT original FROM relists WHERE latest=?", (ad_id,)).fetchone()
                if old_key or not db.execute("SELECT 1 FROM relists WHERE original=? AND latest<>?", (ad_id,ad_id)).fetchone():
                    bad_id = old_key[0] if old_key else ad_id
                    db.execute("DELETE FROM pending WHERE id=?", (bad_id,))
                    db.execute("INSERT OR IGNORE INTO uncertain_offers VALUES (?)", (bad_id,))
                report[ad.link] = (ad.title, why)
                continue
            ad_id, relist = listing_key(db, ad_id, ad)
            if ad_id is None:
                report[ad.link] = (ad.title, relist)
                continue
            kind, model = identity
            if price_note and CARD_ONLY.search(normalize(ad.details)) and re.search(r"tour complete|pc complet|ordinateur complet", normalize(ad.details)):
                kind = "PC"
            status = condition(ad, kind)
            if status == "à vérifier":
                db.execute("INSERT OR IGNORE INTO uncertain_offers VALUES (?)", (ad_id,))
            else:
                db.execute("DELETE FROM uncertain_offers WHERE id=?", (ad_id,))
            memory = salad_memory(ad, model, kind)
            if not memory:
                report[ad.link] = (ad.title, "VRAM dédiée incertaine")
                continue
            variant = f"{model} {memory}go" if memory else f"{model} vram inconnue"
            cents = int(ad[1] * 100)
            old = db.execute("SELECT cents FROM offers WHERE id=?", (ad_id,)).fetchone()
            if old and cents < old[0]:
                previous = Decimal(old[0]) / 100
                relist = " · ".join(filter(None, (relist, f"prix en baisse : {previous} € → {ad.price} €")))

            db.execute("""INSERT INTO offers VALUES (?, ?, ?, ?, ?, NULL)
                ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, model=excluded.model,
                cents=excluded.cents, observed=excluded.observed""", (ad_id, kind, variant, cents, now))
            specs = pc_specs(ad[0] + " " + ad[3]) if kind == "PC" else ("", 0, 0)
            db.execute("INSERT OR REPLACE INTO hardware VALUES (?,?,?,?)", (ad_id, *specs))
            candidates[ad_id] = (ad, kind, model, specs, variant, memory, relist, price_note, listing_id, status)
        for ad_id, (ad, kind, model, specs, variant, memory, relist, price_note, listing_id, status) in candidates.items():
            alerted, = db.execute("SELECT alerted FROM offers WHERE id=?", (ad_id,)).fetchone()
            rows = db.execute("""SELECT cents, cpu, ram, ssd FROM offers LEFT JOIN hardware USING(id)
                WHERE kind=? AND model=? AND observed>=? AND id<>? AND id NOT IN (SELECT id FROM uncertain_offers)""", (kind, variant, cutoff, ad_id)).fetchall()
            peers = [r[0] for r in rows]
            cpu, ram, ssd = specs
            similar = [r[0] for r in rows if (not cpu or r[1] == cpu) and (not ram or r[2] == ram)
                       and (not ssd or r[3] and 0.8 * ssd <= r[3] <= 1.25 * ssd)]
            matched = any(specs) and len(similar) >= 8
            if matched:
                peers = similar
            limit = thresholds.get((kind, variant), thresholds.get((kind, model)))
            reason = "plafond configuré"
            if kind == "PC" and limit is not None:
                # Décotes prudentes sur le plafond, seulement pour le matériel identifié.
                deduction = (20 if 0 < ram < 16 else 0) + (15 if 0 < ssd < 480 else 0)
                if re.search(r"(?:i[3579] [2-7]\d{3}\b|ryzen [3579] [12]\d{3})", cpu):
                    deduction += 30
                limit -= deduction
                if deduction:
                    reason += f" réduit de {deduction} € pour la configuration"
            if limit is not None and len(peers) < 8:
                limit = (limit * Decimal("0.85")).quantize(Decimal("0.01"))
                reason += ", marge de 15 % faute de comparables suffisants"
            if len(peers) >= 8:
                typical = Decimal(str(median(peers))) / 100
                market_limit = (typical * Decimal("0.80")).quantize(Decimal("0.01"))
                limit = min(limit, market_limit) if limit is not None else market_limit
                reason += f", médiane {typical} € sur {len(peers)} annonces" + (" de configuration similaire" if matched else " du même GPU")
            gpu_prices = [r[0] for r in db.execute("""SELECT cents FROM offers WHERE kind='GPU' AND model=?
                AND observed>=? AND id NOT IN (SELECT id FROM uncertain_offers)""",(variant,cutoff))] if kind == "PC" else peers
            asking = Decimal(str(median(gpu_prices))) / 100 if len(gpu_prices) >= 8 else None
            sales = [r[0] for r in db.execute("SELECT cents FROM sales WHERE variant=? AND sold>=?",
                                               (variant, now-90*86400))]
            paid = Decimal(str(median(sales))) / 100 if sales else None
            if asking is not None:
                reason += f" · GPU seul demandé {asking} € ({len(gpu_prices)} annonces)"
            if paid is not None:
                reason += f" · GPU seul payé {paid} € ({len(sales)} ventes sur 90 jours)"
            reliable_paid = paid if len(sales) >= 5 else None
            references = [value for value in (asking, reliable_paid) if value is not None]
            reference = min(references, default=None)
            if kind == "PC" and reference is not None:
                # Marge bornée : une tour peut valoir le détour même sans huit tours comparables.
                gpu_limit = reference + min(Decimal(50), reference * Decimal("0.20"))
                cap = thresholds.get((kind, variant), thresholds.get((kind, model)))
                if cap is not None:
                    gpu_limit = min(gpu_limit, cap)
                limit = min(limit, gpu_limit) if limit is not None else gpu_limit
            if kind == "GPU" and reliable_paid is not None:
                paid_limit = reliable_paid * Decimal("0.80")
                limit = min(limit, paid_limit) if limit is not None else paid_limit
            reason += " · " + price_comparison(peers)
            if limit is None:
                report[ad.link] = (ad.title, "sans plafond ni assez de références")
                continue
            if budget is not None:
                limit = min(limit, budget)
            mode = delivery_mode(ad)
            pickup_only = mode in {"remise en main propre", "retrait uniquement"}
            if pickup_only and not within_radius(ad, area):
                report[ad.link] = (ad.title, "retrait hors rayon ou lieu inconnu")
                db.execute("DELETE FROM pending WHERE id=?", (ad_id,))
                continue
            postage = Decimal(0) if pickup_only else ad.postage
            known_total = ad.price + (ad.buyer_fee or 0) + (postage or 0)
            if kind == "PC" and reference is not None:
                delta = known_total - reference
                reason += f" · tour à {abs(delta)} € de {'plus' if delta >= 0 else 'moins'} que le GPU seul"
            total_cents = int(known_total * 100)
            if known_total > limit or status == "à vérifier":
                report[ad.link] = (ad.title, "état incertain" if status == "à vérifier" else f"{known_total} € avec frais connus, plafond {limit} €")
                db.execute("DELETE FROM pending WHERE id=?", (ad_id,))
                continue
            title, price, link, details = ad[:4]
            text = normalize(title + " " + details)
            notes = [part for part in (cpu.upper(), f"{ram} Go RAM" if ram else "", f"SSD {ssd} Go" if ssd else "") if part]
            notes.extend([getattr(ad, "city", "") or "ville inconnue", mode or "livraison à vérifier"])
            notes.append(f"{memory} Go VRAM" if memory else "mémoire vidéo à vérifier")
            if ad.buyer_fee is None:
                notes.append("frais acheteur à vérifier")
            if postage is None:
                notes.append(f"reste {limit-known_total} € pour le port et les frais inconnus")
            else:
                notes.append(f"{known_total} € frais connus inclus")
            if ad.photo_model:
                notes.append("GPU lu sur photo, à confirmer")
            if CARD_ONLY.search(text):
                notes.append("ATTENTION : prix de la carte seule")
            if price_note:
                notes.append(price_note)
            detection = db.execute("SELECT found,published FROM discovery WHERE id=? ORDER BY found,rowid LIMIT 1", (listing_id,)).fetchone()
            if detection:
                found,published = detection
                notes.append(f"repérée le {clock_label(found)}")
                if published is not None and published <= found:
                    notes.append(f"publiée le {clock_label(published)}, repérée après {(found-published)//60} min")
            if relist:
                notes.append(relist)
            priority = 3
            if (len(peers) >= 8 and ad.buyer_fee is not None and postage is not None
                    and status != "à vérifier" and WORKING.search(text) and not re.search(r"\b(?:pas|non) (?:fonctionnel|test)", text)
                    and not ad.photo_model and not price_note and not CARD_ONLY.search(text)):
                low, middle, high = quantiles(peers, n=4, method="inclusive")
                if high-low <= middle*0.25 and total_cents <= middle*0.70:
                    priority = 4
                    notes.append("prioritaire : au moins 30 % sous la médiane")
            label = f"{kind} · {model.upper()} · {title} · {' · '.join(notes)} ({reason})"
            accepted.add(listing_id)
            db.execute("""INSERT INTO current_deals VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET listing_id=excluded.listing_id,kind=excluded.kind,
                model=excluded.model,title=excluded.title,detail=excluded.detail,price_cents=excluded.price_cents,
                found=CASE WHEN current_deals.total<>excluded.total OR current_deals.listing_id<>excluded.listing_id
                           THEN excluded.found ELSE current_deals.found END,
                total=excluded.total,seen=excluded.seen,link=excluded.link""",
                (ad_id,listing_id,kind,model.upper(),title," · ".join(notes)+f" ({reason})",
                 int(price*100),total_cents,now,now,link))
            if alerted is not None and total_cents >= alerted:
                db.execute("DELETE FROM pending WHERE id=?", (ad_id,))
                continue
            db.execute("INSERT OR IGNORE INTO deals VALUES (?,?,?,?,?,?,?)",(ad_id,total_cents,now,label,str(price),link,listing_id))
            db.execute("""INSERT INTO pending(id,title,price,link,cap,total,remote,retry,priority,salad_checked,pickup_checked,verified_at) VALUES (?,?,?,?,?,?,?,0,?,1,1,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, price=excluded.price,
                link=excluded.link,cap=excluded.cap,total=excluded.total,priority=excluded.priority,verified_at=excluded.verified_at""",
                (ad_id,label,str(price),link,str(limit),total_cents,bool(ntfy_url),priority,now))
        for rejected in ads.keys() - accepted:
            db.execute("DELETE FROM pending WHERE link=?", (ads[rejected].link,))
            db.execute("DELETE FROM current_deals WHERE listing_id=?", (rejected,))
    retry_notifications(state, ntfy_url)
    print(f"{time.strftime('%H:%M:%S')} · {len(ads)} annonce(s) lue(s)", flush=True)


def price_comparison(peers):
    if len(peers) < 8:
        return f"comparaison limitée ({len(peers)} références, minimum 8)"
    low, middle, high = quantiles(peers, n=4, method="inclusive")
    spread = "prix regroupés" if high-low <= middle*0.25 else "prix dispersés, estimation incertaine"
    return f"{spread} · moitié centrale des prix affichés entre {low/100:.0f} et {high/100:.0f} €"


def process_page(page, state, ads, thresholds, endpoint, budget, area, report, source):
    # Envoyer les trouvailles textuelles avant de consacrer du temps aux photos.
    handle_results(state, ads, thresholds, endpoint, budget, area, report, source)
    candidates = {key: ad for key, ad in ads.items() if ad.photos and classify(ad)[1] == "GPU non identifié"}
    if candidates:
        enriched = inspect_photos(page, state, candidates)
        recognized = {key: ad for key, ad in enriched.items() if ad.photo_model}
        if recognized:
            handle_results(state, recognized, thresholds, endpoint, budget, area, report, source)


def catch_up(page, db, state, root, thresholds, endpoint, budget, area, report, reader=fetch):
    # Une page supplémentaire par cycle, en alternant les modèles pour préserver la veille rapide.
    searches = {(kind,model): cap for (kind,model),cap in thresholds.items()
                if re.sub(r" \d+go$", "", model) in SALAD_VRAM}
    for model in SALAD_VRAM:
        searches.setdefault(("GPU",model), None)
    db.execute("""CREATE TABLE IF NOT EXISTS price_cursor
                  (url TEXT PRIMARY KEY, next_page INTEGER, visited INTEGER, signature TEXT)""")
    cursors = {url:(n,t,sig) for url,n,t,sig in db.execute("SELECT * FROM price_cursor")}
    parsed = urlsplit(root)
    base = dict(parse_qsl(parsed.query))
    candidates = {}
    for (kind,model),cap in searches.items():
        query = dict(base, text=model, sort="price", order="asc")
        if kind == "PC":
            query.update(category="15", computer_type="desktop")
        else:
            query["category"] = "83"
            query.pop("computer_type", None)
        ceilings = [value for value in (cap,budget) if value is not None]
        if ceilings:
            query["price"] = f"min-{int(min(ceilings))}"
        query.pop("page", None)
        source = parsed._replace(query=urlencode(query)).geturl()
        number,visited,signature = cursors.get(source,(1,0,""))
        candidates.setdefault(kind, []).append((visited,source,number,signature))
    # Alterner cartes et tours même si les deux listes ont des tailles différentes.
    kind = min(candidates, key=lambda k: (max(item[0] for item in candidates[k]), k))
    _,source,number,previous = min(candidates[kind])
    ads = reader(page, source if number == 1 else f"{source}&page={number}")
    if ads is None:
        return
    process_page(page, state, ads, thresholds, endpoint, budget, area, report, source)
    signature = hashlib.sha256(",".join(sorted(ads)).encode()).hexdigest()
    next_page = number+1 if kind == "PC" and ads and signature != previous else 1
    with db:
        db.execute("INSERT OR REPLACE INTO price_cursor VALUES (?,?,?,?)",
                   (source,next_page,time.time_ns(),signature if next_page > 1 else ""))


def diagnose(page, url, endpoint, reader=fetch):
    ads = reader(page, url)
    priced = sum(ad.price > 0 for ad in ads.values())
    recognized = sum(bool(identify(ad)) for ad in ads.values())
    print(f"Lecture de la recherche : {len(ads)} annonces, {priced} prix et {recognized} GPU identifiés.", flush=True)
    if not priced or not recognized:
        raise PageError("Cette page ne permet pas de confirmer la lecture des prix et des GPU.")
    if not endpoint:
        raise PageError("Renseigne ntfy_url dans config.json pour tester la réception sur ton téléphone.")
    publish(endpoint, "Test de la veille Leboncoin", f"Diagnostic réussi depuis le serveur : {priced} prix et {recognized} GPU identifiés.")
    print("Notification acceptée par ntfy. Vérifie sa réception sur ton téléphone.")


def productive_roots(db, roots):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE name IN ('deals','discovery')")}
    if len(tables) != 2 or len(roots) < 2:
        return []
    scores = dict(db.execute("""SELECT source, count(*) FROM discovery
        WHERE first_source=1 AND found>=? AND EXISTS
            (SELECT 1 FROM deals WHERE listing_id=discovery.id)
        GROUP BY source""", (int(time.time()) - 7*86400,)))
    ranked = sorted((root for root in roots if scores.get(root, 0)), key=scores.get, reverse=True)
    return ranked[:max(1, len(roots)//3)]


def monitor(page, config, urls, interval, thresholds, ntfy_url, once, budget=None, area=None, reader=fetch):
    state = config.with_name(".veille.sqlite3")
    retry_delay = max(interval, 60)
    consecutive_timeouts = 0
    degraded = False

    def record_status(label, delay=0):
        invocation = os.environ.get("INVOCATION_ID")
        if once or not invocation:
            return
        path = state.with_suffix(".status.json")
        temp = path.with_suffix(f".{os.getpid()}.tmp")
        try:
            temp.write_text(json.dumps({"invocation": invocation, "label": label,
                                        "retry": int(time.time()) + delay if delay else 0}), encoding="utf-8")
            temp.replace(path)
        except OSError as error:
            print(f"État du tableau de bord indisponible : {error}", file=sys.stderr)

    record_status("En attente de lecture")

    def signal_status(title, message):
        print(message, flush=True)
        if ntfy_url:
            try:
                publish(ntfy_url, title, message)
            except OSError as error:
                print(f"Notification indisponible : {error}", file=sys.stderr, flush=True)

    def read_results(page, url):
        nonlocal consecutive_timeouts, degraded, retry_delay
        try:
            ads = reader(page, url)
        except ResultsTimeout as error:
            consecutive_timeouts += 1
            if once:
                raise
            print(f"{error} Lecture reportée au prochain cycle.", file=sys.stderr, flush=True)
            record_status("Lecture ralentie", retry_delay if consecutive_timeouts >= 3 else 0)
            if consecutive_timeouts >= 3:
                if not degraded:
                    signal_status("Veille ralentie", "Trois pages illisibles. La veille reste en service et réessaiera automatiquement.")
                    degraded = True
                print(f"Prochaine lecture dans {retry_delay} s.", flush=True)
                time.sleep(retry_delay)
                retry_delay = min(2 * retry_delay, max(900, interval))
            return None
        record_status("En fonctionnement")
        if degraded:
            signal_status("Reprise de la veille", "Les résultats Leboncoin sont de nouveau lisibles.")
            degraded = False
        consecutive_timeouts = 0
        retry_delay = max(interval, 60)
        return ads

    while True:
        try:
            started = time.monotonic()
            retry_notifications(state, ntfy_url)
            report = {}
            roots, initial_depth = urls
            with closing(sqlite3.connect(state)) as db:
                db.execute("CREATE TABLE IF NOT EXISTS frontier (url TEXT PRIMARY KEY, ids TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY, success INTEGER)")
                queue = deque()
                fast = productive_roots(db, roots)
                for root in dict.fromkeys([*fast, *roots]):
                    row = db.execute("SELECT ids FROM frontier WHERE url=?", (root,)).fetchone()
                    queue.append((root, 1, set(json.loads(row[0])) if row else set(), [], set()))
                while queue:
                    root, number, previous, first_ids, scanned = queue.popleft()
                    url = root if number == 1 else f"{root}&page={number}"
                    ads = read_results(page, url)
                    if ads is None:
                        continue
                    process_page(page, state, ads, thresholds, ntfy_url, budget, area, report, root)
                    if number == 1:
                        first_ids = list(ads)
                    overlap = len(previous.intersection(ads))
                    if (not ads or set(ads) <= scanned or
                            previous and overlap >= min(3, len(previous)) or
                            not previous and number >= initial_depth):
                        db.execute("INSERT OR REPLACE INTO frontier VALUES (?,?)", (root, json.dumps(first_ids)))
                    else:
                        scanned.update(ads)
                        queue.append((root, number+1, previous, first_ids, scanned))
                    db.execute("INSERT OR REPLACE INTO health VALUES (1,?)", (int(time.time()),))
                    db.commit()
                if roots:
                    catch_up(page, db, state, roots[0], thresholds, ntfy_url, budget, area, report, read_results)
                with db:
                    db.execute("CREATE TABLE IF NOT EXISTS report(link TEXT PRIMARY KEY,title TEXT,reason TEXT)")
                    db.execute("DELETE FROM report")
                    db.executemany("INSERT INTO report VALUES (?,?,?)", ((link,*entry) for link,entry in report.items()))
                if not once and fast and time.monotonic() < started + interval/2:
                    time.sleep(max(0, started + interval/2 - time.monotonic()))
                    for root in fast:
                        if time.monotonic() >= started + interval:
                            break
                        ads = read_results(page, root)
                        if ads is None:
                            continue
                        process_page(page, state, ads, thresholds, ntfy_url, budget, area, {}, root)
        except ServerPause as error:
            if once:
                raise
            print(error, flush=True)
            record_status(f"En pause · HTTP {error.status}", error.seconds)
            if error.status == 403 and not degraded:
                signal_status("Veille en pause", f"Leboncoin refuse la lecture (403). Nouvel essai automatique dans {error.seconds // 60} min au plus tôt.")
                degraded = True
            time.sleep(error.seconds)
            continue
        except ConnectionError as error:
            if once:
                raise
            print(f"Erreur de connexion ({error}). Nouvel essai dans {retry_delay} s.", file=sys.stderr, flush=True)
            record_status("Connexion interrompue", retry_delay)
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, max(900, interval))
            continue
        if once:
            break
        request = state.with_suffix(".scan")
        while not request.exists():
            remaining = started + interval - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(2, remaining))
        request.unlink(missing_ok=True)


def run(config, once, diagnostic=False):
    try:
        from playwright.sync_api import Error as BrowserError, sync_playwright
    except ImportError as error:
        raise PageError("Playwright manque. Sur Linux, lance bash lancer-linux.sh --installer.") from error
    url, interval, thresholds, ntfy_url, budget, area, spacing = load_config(config)
    reader = SearchReader(config.with_name(".veille.sqlite3"), spacing)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                if diagnostic:
                    diagnose(page, url[0][0], ntfy_url, reader)
                else:
                    monitor(page, config, url, interval, thresholds, ntfy_url, once, budget, area, reader)
            finally:
                browser.close()
    except BrowserError as error:
        raise BrowserFailure(f"Erreur Chromium : {str(error).splitlines()[0]}") from error


def main():
    parser = argparse.ArgumentParser(description="Veille locale des nouvelles annonces de cartes graphiques.")
    parser.add_argument("--verifier-config", action="store_true", help="Vérifier la configuration localement.")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--une-fois", action="store_true", help="Effectue une seule vérification.")
    parser.add_argument("--expliquer", action="store_true", help="Afficher les annonces écartées au dernier passage terminé.")
    parser.add_argument("--bons-plans", action="store_true", help="Offres repérées dans les dernières 24 heures.")
    parser.add_argument("--statistiques", action="store_true", help="Délais de découverte et doublons par recherche sur sept jours.")
    parser.add_argument("--diagnostic", action="store_true", help="Tester la lecture réelle et envoyer une notification ntfy de test.")
    parser.add_argument("--importer-ventes", type=Path, help="Importer des ventes conclues de cartes seules depuis un fichier JSON autorisé.")
    args = parser.parse_args()
    try:
        if args.verifier_config:
            load_config(args.config)
            print("Configuration valide.")
            return 0
        if args.importer_ventes:
            import_sales(args.config.with_name(".veille.sqlite3"), args.importer_ventes)
            return 0
        if args.bons_plans or args.statistiques:
            review_history(args.config.with_name(".veille.sqlite3"),args.statistiques)
            return 0
        if args.expliquer:
            explain(args.config.with_name(".veille.sqlite3"))
            return 0
        run(args.config, args.une_fois, args.diagnostic)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, PageError, sqlite3.Error) as error:
        if args.verifier_config or args.bons_plans or args.statistiques or args.expliquer:
            print(f"Commande impossible. {error}", file=sys.stderr)
            return 2
        if args.importer_ventes:
            print(f"Import impossible. {error}", file=sys.stderr)
            return 1
        if args.diagnostic:
            print(f"Diagnostic incomplet. {error}", file=sys.stderr)
            return 1
        try:
            endpoint = load_config(args.config)[3]
            if endpoint:
                last = "aucun passage enregistré"
                state = args.config.with_name(".veille.sqlite3")
                if state.exists():
                    with closing(sqlite3.connect(state)) as db:
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='health'").fetchone():
                            row = db.execute("SELECT success FROM health WHERE id=1").fetchone()
                            if row:
                                last = time.strftime("%d/%m/%Y %H:%M %Z", time.localtime(row[0]))
                title = "Incident Chromium" if isinstance(error, BrowserFailure) else "Arret de la veille Leboncoin"
                publish(endpoint, title, f"{error}\nDernier passage réussi : {last}")
        except (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error) as delivery_error:
            print(f"Alerte d’arrêt indisponible ({type(delivery_error).__name__}).", file=sys.stderr)
        print(f"Veille arrêtée. {error}", file=sys.stderr)
        return 75 if isinstance(error, BrowserFailure) else 2
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
