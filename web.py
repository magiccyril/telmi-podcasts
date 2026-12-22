#!/usr/bin/env python3
"""
Backoffice de telmi-podcasts : voir les packs, leurs épisodes et le résultat des mises à jour,
ajouter ou retirer un podcast, lancer une mise à jour.

Usage : python3 web.py [--data DOSSIER] [--host 0.0.0.0] [--port 8080]

Bibliothèque standard uniquement. Aucune authentification ici : sur Harbour, c'est Authelia qui
la fait devant (vhost telmi.* de swag). Aucun MP3 ni pack n'est jamais supprimé par ce serveur.
"""

import argparse
import html
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from mutagen.id3 import ID3
from PIL import Image

import update
from download_podcast import (
    filter_episodes, get_show_id, match_key, normalize, radiofrance_episodes, rss_episodes,
    safe_folder_name, search_shows,
)
from generate_pack import extract_date, extract_title, pack_slug

DATA = update.DEFAULT_DATA
REMOVED = "podcasts.retires.json"   # packs retirés, avec leur uuid : on peut les remettre
LOG_NAME = re.compile(r"^update-(\d{4}-\d{2}-\d{2})(?:-([\w-]+))?\.log$")
ALERT_DAYS = 7
STYLE = (Path(__file__).parent / "web.css")

CONFIG_LOCK = threading.Lock()   # lecture-modification-écriture de podcasts.json
RUN_LOCK = threading.Lock()
RUN: Optional[subprocess.Popen] = None


class Refused(Exception):
    """Demande impossible, avec un message à montrer tel quel."""


def e(text) -> str:
    return html.escape(str(text), quote=True)


# --- Lecture des données ---

def entries() -> list:
    return json.loads(update.CONFIG.read_text())


def removed_entries() -> list:
    path = DATA / REMOVED
    return json.loads(path.read_text()) if path.is_file() else []


def write_json(path: Path, value) -> None:
    """Écriture atomique : update.py ne doit jamais lire un fichier à moitié écrit."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def sources(entry: dict) -> list:
    return entry.get("sections") or [entry]


def mp3s(source: dict) -> list:
    folder = update.source_dir(source, DATA)
    return sorted(folder.glob("*.mp3")) if folder.is_dir() else []


_tags: dict = {}


def mp3_info(path: Path) -> dict:
    """Titre, date et état de la pub d'un MP3, gardés en mémoire tant que le fichier ne change pas."""
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = _tags.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        mark = ID3(path).get("TXXX:telmi_intro")
        mark = str(mark.text[0]) if mark else ""
    except Exception:
        mark = ""
    info = {"title": extract_title(path) or path.stem, "date": extract_date(path),
            "ad_missed": "introuvable" in mark or "non mesurée" in mark}
    _tags[path] = (key, info)
    return info


def lock_text() -> str:
    try:
        return (DATA / update.LOCK_NAME).read_text().strip()
    except FileNotFoundError:
        return ""


def next_run() -> Optional[datetime]:
    hour = os.environ.get("TELMI_HOUR")
    if not hour:
        return None
    h, m = map(int, hour.split(":"))
    now = datetime.now()
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


# --- Journaux ---

_runs: dict = {}


def parse_log(text: str) -> dict:
    """Résume un journal d'update.py : épisodes téléchargés, packs régénérés, alertes, état."""
    run = {"downloads": [], "built": [], "ads": [], "unsorted": [], "errors": [], "state": "interrompue"}
    pack = section = ""
    tail = ""   # bloc final en cours de lecture
    for line in text.splitlines():
        s = line.strip()
        if line.startswith("=== "):
            pack, section, tail = line[4:].strip(), "", ""
        elif s.startswith("-- "):
            section = s[3:]
        elif m := re.match(r"^\[\d+/\d+\] (.+) \(\d{4}-\d{2}-\d{2}\)$", s):
            run["downloads"].append((pack, section, m[1]))
        elif "⚠ générique introuvable" in s:
            for name in s.split(" : ", 1)[-1].split(", "):
                run["ads"].append((pack, section, name))
        elif s.startswith("Pub non mesurée"):
            tail = "ads"
        elif s.startswith("Épisodes non classés"):
            tail = "unsorted"
        elif s.startswith(("Packs à importer", "Packs régénérés")):
            tail, run["state"] = "built", "terminée"
        elif s == "Rien de nouveau.":
            tail, run["state"] = "", "terminée"
        elif s.startswith("Une mise à jour tourne déjà"):
            run["state"] = "sautée"
        elif re.match(r"^(→ )?Erreur\b", s) or s.startswith("Traceback"):
            where = " › ".join(x for x in (pack, section) if x)
            run["errors"].append(f"{where} : {s}" if where else s)
        elif tail == "ads" and (m := re.match(r"^(.+) › (.+) : (.+\.mp3)$", s)):
            run["ads"].append((m[1], m[2], m[3]))
        elif tail == "unsorted" and (m := re.match(r"^(.+) › (.+) : (\d+) épisode", s)):
            run["unsorted"].append((m[1], m[2], int(m[3])))
        elif tail == "built" and s.endswith(".zip"):
            run["built"].append(Path(s).stem.replace("_", " "))
    if any("Traceback" in x for x in run["errors"]):
        run["state"] = "en échec"
    return run


def runs() -> list:
    """Les mises à jour, de la plus récente à la plus ancienne."""
    found = []
    folder = DATA / "logs"
    for path in folder.glob("update-*.log") if folder.is_dir() else []:
        if not LOG_NAME.match(path.name):
            continue
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
        if path.name not in _runs or _runs[path.name][0] != key:
            _runs[path.name] = (key, parse_log(path.read_text(errors="replace")))
        run = dict(_runs[path.name][1])
        run.update(name=path.name, end=datetime.fromtimestamp(st.st_mtime),
                   manual=bool(LOG_NAME.match(path.name)[2]))
        found.append(run)
    found.sort(key=lambda r: r["end"], reverse=True)
    if found and found[0]["state"] == "interrompue" and lock_text():
        found[0]["state"] = "en cours"
    return found


def alerts(all_runs: list, packs: list) -> list:
    """Ce qui demande un coup d'œil, d'après les journaux des derniers jours : (type, texte, lien).
    Une pub coupée à la main depuis disparaît de la liste (le tag du MP3 a changé)."""
    by_title = {p["title"]: p for p in packs}
    out, seen = [], set()
    limit = datetime.now() - timedelta(days=ALERT_DAYS)
    for i, run in enumerate(r for r in all_runs if r["end"] > limit):
        if i == 0:
            for err in run["errors"]:
                out.append(("Erreur", err, f"/journal/{quote(run['name'])}"))
        for pack, section, name in run["ads"]:
            entry = by_title.get(pack)
            key = (pack, match_key(Path(name).stem))
            if not entry or key in seen:
                continue
            seen.add(key)
            for src in sources(entry):
                hit = next((f for f in mp3s(src) if match_key(f.stem) == key[1]), None)
                if hit and mp3_info(hit)["ad_missed"]:
                    out.append(("Pub non coupée", f"{mp3_info(hit)['title']} ({pack})", f"/pack/{entry['uuid']}"))
                    break
        for pack, section, n in run["unsorted"]:
            entry = by_title.get(pack)
            if entry:
                out.append(("À ranger", f"{n} épisode{'s' * (n > 1)} dans « {section} » ({pack})",
                            f"/pack/{entry['uuid']}"))
    return out


# --- Actions ---

def words(text: str) -> list:
    return [w.strip() for w in re.split(r"[,\n]", text) if w.strip()]


def read_source(params: dict):
    """(source, titre du podcast, épisodes) d'après les paramètres `radiofrance` ou `rss`."""
    try:
        if params.get("radiofrance"):
            show = params["radiofrance"]
            if not re.fullmatch(r"[0-9a-f-]{36}", show):
                raise Refused("Identifiant Radio France invalide.")
            title, _, eps = radiofrance_episodes(show, params.get("nom", ""))
            return {"radiofrance": show}, title, eps
        url = params.get("rss", "")
        # urllib sait aussi lire file:// : n'accepter que le web
        if urlsplit(url).scheme not in ("http", "https"):
            raise Refused("Il faut une adresse qui commence par http:// ou https://.")
        title, _, eps = rss_episodes(url)
        return {"rss": url}, title, eps
    except Refused:
        raise
    except (Exception, SystemExit) as err:
        raise Refused(f"Impossible de lire ce podcast : {err}")


def add_entry(source: dict, title: str, include: list, exclude: list) -> dict:
    title = title.strip()
    if not normalize(title).strip() or not safe_folder_name(title).strip(". "):
        raise Refused("Il faut un titre.")
    entry = {"title": title, **source}
    if include:
        entry["include"] = include
    if exclude:
        entry["exclude"] = exclude
    entry.update(uuid=str(uuid.uuid4()), version=0)
    with CONFIG_LOCK:
        current = entries()
        # Un même titre donnerait le même ZIP ; un même dossier mélangerait les MP3. Vrai aussi
        # pour un pack retiré, dont les fichiers sont toujours là.
        for other in current + removed_entries():
            folders = {normalize(update.source_dir(s, DATA).name) for s in sources(other)}
            if (normalize(pack_slug(other["title"])) == normalize(pack_slug(title))
                    or normalize(safe_folder_name(title)) in folders):
                raise Refused(f"Ce titre est déjà utilisé par « {other['title']} ». Choisis-en un autre.")
        write_json(update.CONFIG, current + [entry])
    return entry


def move_entry(uid: str, restore: bool) -> dict:
    """Retire un pack du suivi, ou l'y remet. Ses fichiers et son uuid sont gardés."""
    if lock_text():
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")
    with CONFIG_LOCK:
        active, retired = entries(), removed_entries()
        src, dst = (retired, active) if restore else (active, retired)
        entry = next((x for x in src if x.get("uuid") == uid), None)
        if entry is None:
            raise Refused("Ce pack n'existe pas.")
        src.remove(entry)
        dst.append(entry)
        # La destination d'abord : une coupure entre les deux laisse un doublon, pas une perte
        files = [(update.CONFIG, active), (DATA / REMOVED, retired)]
        for path, value in files if restore else reversed(files):
            write_json(path, value)
    return entry


def start_update(title: str = "") -> None:
    """Lance update.py en arrière-plan, avec son journal à côté de ceux de la nuit."""
    global RUN
    with RUN_LOCK:
        if lock_text() or (RUN and RUN.poll() is None):
            raise Refused("Une mise à jour est déjà en cours.")
        logs = DATA / "logs"
        logs.mkdir(exist_ok=True)
        log = logs / f"update-{datetime.now():%Y-%m-%d-%H%M%S}.log"
        cmd = [sys.executable, str(Path(__file__).parent / "update.py"), "--data", str(DATA)]
        if title:
            cmd += ["--", title]
        with open(log, "w") as out:
            RUN = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        threading.Thread(target=RUN.wait, daemon=True).start()


def thumbnail(uid: str) -> Optional[bytes]:
    entry = next((x for x in entries() + removed_entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    path = DATA / f"{pack_slug(entry['title'])}_pack" / "cover.png"
    if not path.is_file():
        path = update.source_dir(sources(entry)[0], DATA) / "title.png"
    if not path.is_file():
        return None
    img = Image.open(path).convert("RGB")
    img.thumbnail((240, 240))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82)
    return out.getvalue()


# --- Pages ---

MONTHS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()


def day(d: datetime, hour: bool = True) -> str:
    delta = (d.date() - datetime.now().date()).days
    name = {0: "aujourd'hui", -1: "hier", 1: "demain"}.get(delta, f"{d.day} {MONTHS[d.month - 1]}")
    if abs(delta) > 300:
        name += f" {d.year}"
    return f"{name} à {d:%H:%M}" if hour else name


def short_date(iso: str) -> str:
    try:
        return day(datetime.strptime(iso[:10], "%Y-%m-%d"), hour=False)
    except ValueError:
        return iso


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n > 1 else ''}"


def layout(title: str, body: str, tab: str = "", refresh: bool = False) -> bytes:
    nav = "".join(f'<a href="{href}"{" aria-current=page" if tab == key else ""}>{label}</a>'
                  for key, href, label in (("packs", "/", "Packs"), ("journal", "/journal", "Mises à jour"),
                                           ("ajouter", "/ajouter", "Ajouter")))
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{'<meta http-equiv="refresh" content="15">' if refresh else ''}
<title>{e(title)} · Boîte à histoires</title><link rel="stylesheet" href="/style.css"></head>
<body><header><a class="brand" href="/">Boîte à histoires</a><nav>{nav}</nav></header>
<main>{body}</main></body></html>""".encode()


def button(action: str, label: str, fields: Optional[dict] = None, cls: str = "") -> str:
    hidden = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in (fields or {}).items())
    return f'<form method="post" action="{action}">{hidden}<button class="{cls}">{e(label)}</button></form>'


def run_summary(run: dict) -> str:
    bits = []
    if run["downloads"]:
        bits.append(plural(len(run["downloads"]), "épisode") + (" téléchargés" if len(run["downloads"]) > 1 else " téléchargé"))
    if run["built"]:
        bits.append(plural(len(run["built"]), "pack") + (" régénérés" if len(run["built"]) > 1 else " régénéré"))
    if run["errors"]:
        bits.append(plural(len(run["errors"]), "erreur"))
    return ", ".join(bits) or ("rien de nouveau" if run["state"] == "terminée" else "")


def page_home() -> bytes:
    packs, all_runs, busy = entries(), runs(), lock_text()
    last = all_runs[0] if all_runs else None
    if busy:
        head = "<h1>Mise à jour en cours</h1>"
    elif last and last["state"] in ("en échec", "interrompue"):
        head = f"<h1>La dernière mise à jour a été {'interrompue' if last['state'] == 'interrompue' else 'un échec'}</h1>"
    else:
        head = "<h1>Les packs sont à jour</h1>" if last else "<h1>Aucune mise à jour pour l'instant</h1>"
    info = ""
    if last:
        summary = run_summary(last)
        info = (f'<a href="/journal/{quote(last["name"])}">{"Commencée" if busy else "Dernière mise à jour"} '
                f'{"" if busy else e(day(last["end"]))}</a>{" : " + e(summary) if summary else ""}. ')
        if busy:
            info = f'<a href="/journal/{quote(last["name"])}">Voir le journal</a>. '
    if at := next_run():
        info += f"Prochaine {e(day(at))}."
    status = (f'<section class="status"><div>{head}<p>{info}</p></div>'
              f'{"" if busy else button("/lancer", "Mettre à jour maintenant", cls="primary")}</section>')

    todo = alerts(all_runs, packs)
    todo_html = ""
    if todo:
        items = "".join(f'<li><span class="tag">{e(kind)}</span> <a href="{link}">{e(text)}</a></li>'
                        for kind, text, link in todo)
        todo_html = f'<section><h2>À regarder</h2><ul class="todo">{items}</ul></section>'

    def card(entry: dict) -> str:
        n = sum(len(mp3s(s)) for s in sources(entry))
        zip_path = DATA / f"{pack_slug(entry['title'])}.zip"
        if zip_path.is_file():
            st = zip_path.stat()
            when = f"Pack du {day(datetime.fromtimestamp(st.st_mtime), hour=False)}".replace("du hier", "d'hier").replace("du aujourd", "d'aujourd")
        else:
            when = "Pas encore téléchargé"
        return (f'<li><a href="/pack/{entry["uuid"]}"><img src="/cover/{entry["uuid"]}" alt="" loading="lazy">'
                f'<strong>{e(entry["title"])}</strong><span>{plural(n, "épisode")}</span><span>{e(when)}</span></a></li>')

    with ThreadPoolExecutor(8) as pool:
        cards = "".join(pool.map(card, packs))
    retired = removed_entries()
    old = ""
    if retired:
        rows = "".join(f'<li><span>{e(x["title"])}</span>{button("/remettre", "Remettre", {"uuid": x["uuid"]})}</li>'
                       for x in retired)
        old = f'<section><h2>Packs retirés</h2><p>Leurs fichiers sont toujours sur le NAS.</p><ul class="rows">{rows}</ul></section>'
    return layout("Packs", f'{status}{todo_html}<section><h2>{plural(len(packs), "pack")}</h2>'
                           f'<ul class="packs">{cards}</ul></section>{old}', "packs", refresh=bool(busy))


def page_pack(uid: str) -> Optional[bytes]:
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    blocks, total = [], 0
    with ThreadPoolExecutor(12) as pool:
        for src in sources(entry):
            infos = list(pool.map(mp3_info, mp3s(src)))
            total += len(infos)
            rows = "".join(
                f'<li><span>{e(i["title"])}{" <span class=tag>Pub non coupée</span>" if i["ad_missed"] else ""}</span>'
                f'<time>{e(short_date(i["date"]))}</time></li>' for i in infos)
            filt = ""
            if src.get("others"):
                filt = "<p>Reçoit les épisodes qu'aucune autre section ne prend.</p>"
            else:
                if src.get("include"):
                    filt += f"<p>Seulement les titres contenant : {e(', '.join(src['include']))}</p>"
                if src.get("exclude"):
                    filt += f"<p>Sauf les titres contenant : {e(', '.join(src['exclude']))}</p>"
            content = filt + (f'<ol class="rows">{rows}</ol>' if rows else "<p>Aucun épisode téléchargé.</p>")
            if entry.get("sections"):
                opened = " open" if any(i["ad_missed"] for i in infos) else ""
                blocks.append(f'<details{opened}><summary>{e(src["title"])} <span>{plural(len(infos), "épisode")}</span></summary>{content}</details>')
            else:
                blocks.append(content)
    origin = sorted({"Radio France" if "radiofrance" in s else urlsplit(s.get("rss", "")).hostname or "RSS"
                     for s in sources(entry)})
    busy = lock_text()
    actions = "" if busy else (
        button("/lancer", "Mettre à jour ce pack", {"uuid": uid}, "primary")
        + f'<a class="button" href="/retirer/{uid}">Retirer</a>')
    body = (f'<section class="pack-head"><img src="/cover/{uid}" alt=""><div><h1>{e(entry["title"])}</h1>'
            f'<p>{plural(total, "épisode")}, version {entry.get("version", 0)}, source : {e(", ".join(origin))}</p>'
            f'<div class="actions">{actions}</div></div></section><section>{"".join(blocks)}</section>')
    return layout(entry["title"], body, "packs")


def page_remove(uid: str) -> Optional[bytes]:
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    return layout("Retirer", f"""<section class="narrow"><h1>Retirer « {e(entry['title'])} » ?</h1>
<p>Le pack ne sera plus mis à jour. Ses épisodes restent sur le NAS et sur les cartes des Miyoo, et tu pourras le remettre depuis la page Packs.</p>
<div class="actions">{button("/retirer", "Retirer le pack", {"uuid": uid}, "primary")}<a class="button" href="/pack/{uid}">Annuler</a></div></section>""")


def page_runs() -> bytes:
    rows = "".join(
        f'<li><a href="/journal/{quote(r["name"])}">{e(day(r["end"]))}</a>'
        f'<span>{"À la main" if r["manual"] else "Nuit"}, {e(r["state"])}{" : " + e(run_summary(r)) if run_summary(r) else ""}</span></li>'
        for r in runs())
    return layout("Mises à jour", f'<section><h1>Mises à jour</h1>'
                  f'{f"<ul class=rows>{rows}</ul>" if rows else "<p>Aucun journal.</p>"}</section>', "journal")


def page_run(name: str) -> Optional[bytes]:
    run = next((r for r in runs() if r["name"] == name), None)
    if not run:
        return None
    parts = [f'<h1>Mise à jour : {e(day(run["end"]))}</h1><p>{"À la main" if run["manual"] else "Nuit"}, {e(run["state"])}'
             f'{" : " + e(run_summary(run)) if run_summary(run) else ""}</p>']
    if run["errors"]:
        parts.append("<h2>Erreurs</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in run["errors"]) + "</ul>")
    if run["downloads"]:
        rows = "".join(f"<li><span>{e(t)}</span><span>{e(p)}{' › ' + e(s) if s else ''}</span></li>"
                       for p, s, t in run["downloads"])
        parts.append(f'<h2>Épisodes téléchargés</h2><ul class="rows">{rows}</ul>')
    if run["built"]:
        parts.append("<h2>Packs régénérés</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in run["built"]) + "</ul>")
    text = (DATA / "logs" / name).read_text(errors="replace")
    parts.append(f"<details><summary>Journal complet</summary><pre>{e(text)}</pre></details>")
    return layout("Mise à jour", f"<section>{''.join(parts)}</section>", "journal",
                  refresh=run["state"] == "en cours")


def page_search(query: str) -> bytes:
    results = ""
    if query:
        try:
            found = search_shows(query)
        except Exception as err:
            raise Refused(f"La recherche Radio France ne répond pas : {err}")
        rows = "".join(
            f'<li><a href="/ajouter/apercu?{e(urlencode({"radiofrance": r["id"], "nom": html.unescape(r["title"])}))}">'
            f'{e(html.unescape(r["title"]))}</a><span>{e(r["station"])}</span></li>' for r in found)
        results = (f'<ul class="rows">{rows}</ul>' if rows else
                   "<p>Aucun podcast Radio France ne correspond. Pour un autre podcast, colle l'adresse de son flux RSS.</p>")
    return layout("Ajouter", f"""<section class="narrow"><h1>Ajouter un podcast</h1>
<form action="/ajouter" class="stack"><label for="q">Nom d'un podcast Radio France, ou adresse d'un flux RSS</label>
<div class="line"><input id="q" name="q" value="{e(query)}" required autofocus><button class="primary">Chercher</button></div></form>
{results}</section>""", "ajouter")


def page_preview(params: dict, error: str = "") -> bytes:
    source, show, eps = read_source(params)
    show = html.unescape(show)
    include, exclude = words(params.get("include", "")), words(params.get("exclude", ""))
    kept = filter_episodes(eps, include, exclude)
    same = [x["title"] for x in entries() if any(s.get(k) == v for s in sources(x) for k, v in source.items())]
    key, value = next(iter(source.items()))
    warn = f'<p class="notice">Cette source alimente déjà {e(", ".join(same))}. Filtre les épisodes pour ne pas les avoir en double.</p>' if same else ""
    rows = "".join(f'<li><span>{e(x["title"])}</span><time>{e(short_date(datetime.fromtimestamp(x["timestamp"]).strftime("%Y-%m-%d")))}</time></li>'
                   for x in kept[:200])
    more = f"<p>Et {len(kept) - 200} autres.</p>" if len(kept) > 200 else ""
    return layout("Ajouter", f"""<section class="narrow"><h1>{e(show or 'Nouveau podcast')}</h1>
{f'<p class="notice" role="alert">{e(error)}</p>' if error else ''}{warn}
<form method="post" action="/ajouter" class="stack">
<input type="hidden" name="{key}" value="{e(value)}"><input type="hidden" name="nom" value="{e(show)}">
<label>Titre du pack, lu à voix haute par la boîte<input name="title" value="{e(params.get('title') or show)}" required></label>
<label>Garder seulement les titres contenant (facultatif, mots séparés par des virgules)<input name="include" value="{e(', '.join(include))}"></label>
<label>Écarter les titres contenant (facultatif)<input name="exclude" value="{e(', '.join(exclude))}" placeholder="bande-annonce"></label>
<label class="check"><input type="checkbox" name="now" value="1" checked> Télécharger tout de suite</label>
<div class="actions"><button class="primary">Ajouter le pack</button>
<button formmethod="get" formaction="/ajouter/apercu" formnovalidate>Tester les filtres</button></div></form>
<h2>{plural(len(kept), 'épisode')} sur {len(eps)}</h2><ol class="rows">{rows}</ol>{more}</section>""", "ajouter")


def page_message(title: str, text: str) -> bytes:
    return layout(title, f'<section class="narrow"><h1>{e(title)}</h1><p>{e(text)}</p><p><a href="/">Retour aux packs</a></p></section>')


# --- Serveur ---

class Handler(BaseHTTPRequestHandler):
    server_version = "telmi-podcasts"
    sys_version = ""

    def log_message(self, fmt, *args):
        if self.path != "/sante":
            super().log_message(fmt, *args)

    def reply(self, body: bytes, status: int = 200, ctype: str = "text/html; charset=utf-8", cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; img-src 'self'; style-src 'self'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, to: str):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def guarded(self, action):
        try:
            action()
        except Refused as err:
            self.reply(page_message("Ce n'est pas possible", str(err)), 400)
        except BrokenPipeError:
            pass
        except Exception:
            traceback.print_exc()
            self.reply(page_message("Erreur", "Le détail est dans les journaux du conteneur."), 500)

    def do_GET(self):
        self.guarded(self.get)

    do_HEAD = do_GET

    def do_POST(self):
        self.guarded(self.post)

    def get(self):
        url = urlsplit(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = [p for p in url.path.split("/") if p]
        page = None
        if url.path == "/sante":   # répond 503 si le partage NAS n'est plus là
            ok = update.CONFIG.is_file()
            return self.reply(b"ok" if ok else b"donnees inaccessibles", 200 if ok else 503, "text/plain")
        if url.path == "/style.css":
            return self.reply(STYLE.read_bytes(), ctype="text/css; charset=utf-8", cache="max-age=300")
        if not update.CONFIG.is_file():
            return self.reply(page_message("NAS inaccessible", "Le dossier des histoires n'est pas monté."), 503)
        if not parts:
            page = page_home()
        elif parts[0] == "cover" and len(parts) == 2:
            img = thumbnail(parts[1])
            if img:
                return self.reply(img, ctype="image/jpeg", cache="private, max-age=3600")
        elif parts[0] == "pack" and len(parts) == 2:
            page = page_pack(parts[1])
        elif parts[0] == "retirer" and len(parts) == 2:
            page = page_remove(parts[1])
        elif parts == ["journal"]:
            page = page_runs()
        elif parts[0] == "journal" and len(parts) == 2:
            page = page_run(parts[1])
        elif parts == ["ajouter"]:
            q = params.get("q", "").strip()
            if "://" in q:
                return self.redirect("/ajouter/apercu?" + urlencode(self.from_url(q)))
            page = page_search(q)
        elif parts == ["ajouter", "apercu"]:
            page = page_preview(params)
        if page is None:
            return self.reply(page_message("Page introuvable", "Cette adresse ne mène à rien."), 404)
        self.reply(page)

    @staticmethod
    def from_url(url: str) -> dict:
        host = urlsplit(url).hostname or ""
        if host == "radiofrance.fr" or host.endswith(".radiofrance.fr"):
            try:
                show_id, title = get_show_id(urlsplit(url).path.rstrip("/").split("/")[-1])
            except (Exception, SystemExit) as err:
                raise Refused(f"Podcast Radio France introuvable : {err}")
            return {"radiofrance": show_id, "nom": re.sub(r"<[^>]+>", "", title)}
        return {"rss": url}

    def same_origin(self) -> bool:
        """Refuse un formulaire envoyé depuis un autre site (la session Authelia suivrait)."""
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site == "same-origin"
        origin = self.headers.get("Origin")
        return bool(origin) and urlsplit(origin).netloc == self.headers.get("Host")

    def post(self):
        size = int(self.headers.get("Content-Length") or 0)
        if size > 100_000:
            raise Refused("Formulaire trop long.")
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()}
        if not self.same_origin():
            return self.reply(page_message("Refusé", "Cette demande vient d'un autre site."), 403)
        path = urlsplit(self.path).path
        if path == "/lancer":
            title = ""
            if form.get("uuid"):
                title = next((x["title"] for x in entries() if x["uuid"] == form["uuid"]), None)
                if title is None:
                    raise Refused("Ce pack n'existe pas.")
            start_update(title)
            time.sleep(1)   # le temps que le verrou soit posé, pour que l'accueil le voie
            return self.redirect("/")
        if path == "/retirer":
            move_entry(form.get("uuid", ""), restore=False)
            return self.redirect("/")
        if path == "/remettre":
            entry = move_entry(form.get("uuid", ""), restore=True)
            return self.redirect(f"/pack/{entry['uuid']}")
        if path == "/ajouter":
            source, _, eps = read_source(form)
            include, exclude = words(form.get("include", "")), words(form.get("exclude", ""))
            try:
                if not filter_episodes(eps, include, exclude):
                    raise Refused("Aucun épisode ne passe ces filtres.")
                entry = add_entry(source, form.get("title", ""), include, exclude)
            except Refused as err:
                return self.reply(page_preview(form, str(err)), 400)
            if form.get("now") and not lock_text():
                start_update(entry["title"])
                time.sleep(1)
                return self.redirect("/")
            return self.redirect(f"/pack/{entry['uuid']}")
        self.reply(page_message("Page introuvable", "Cette adresse ne mène à rien."), 404)


def main() -> None:
    global DATA
    parser = argparse.ArgumentParser(description="Backoffice de telmi-podcasts")
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    DATA = args.data
    os.umask(0o002)
    socket.setdefaulttimeout(30)   # Radio France ou un flux qui ne répond plus
    # Sans use_data() : le serveur doit démarrer, et le dire, même si le NAS est absent
    update.CONFIG_DIR, update.CONFIG = DATA, DATA / "podcasts.json"
    server = ThreadingHTTPServer((args.host, args.port), Handler)

    def stop(*_):
        # update.py retire son verrou en s'arrêtant ; sinon il bloquerait les 12 h suivantes
        if RUN and RUN.poll() is None:
            RUN.terminate()
            try:
                RUN.wait(20)
            except subprocess.TimeoutExpired:
                pass
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"backoffice sur http://{args.host}:{args.port}, données dans {DATA}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
