#!/usr/bin/env python3
"""
Backoffice de telmi-podcasts : voir les packs, leurs épisodes et le résultat des mises à jour,
ajouter ou retirer un podcast, lancer une mise à jour.

Usage : python3 web.py [--data DOSSIER] [--host 0.0.0.0] [--port 8080]

Bibliothèque standard uniquement. Aucune authentification ici : sur Harbour, c'est Authelia qui
la fait devant (vhost telmi.* de swag). Aucun MP3 ni pack n'est jamais supprimé par ce serveur.
"""

import argparse
import copy
import hashlib
import html
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from mutagen.id3 import ID3
from mutagen.mp3 import MP3
from PIL import Image, ImageOps

import download_podcast
import update
from download_podcast import (
    filter_episodes, get_show_id, match_key, normalize,
    safe_folder_name, search_shows, title_key,
)
from generate_pack import extract_date, extract_title, pack_slug, short_title
from intro import NO_AD, SUITE_SECONDS, cut_manually, mark_no_ad, ref_id, save_reference, suite_path
from lengths import LENGTH_TAG, MAX_TRIES, parse_state

DATA = update.DEFAULT_DATA
REMOVED = "podcasts.retires.json"   # packs retirés, avec leur uuid : on peut les remettre
LOG_NAME = re.compile(r"^update-(\d{4}-\d{2}-\d{2})(?:-([\w-]+))?\.log$")
ORIGINALS = ".originaux"             # épisodes d'avant leur coupe, pour pouvoir l'annuler
SET_ASIDE = ".exclus"                # épisodes exclus d'un pack, pour pouvoir les remettre
ALERT_DAYS = 7
ALERT_MAX = 6                        # épisodes à ranger listés sur l'accueil, par section
STATIC = {"/style.css": ("web.css", "text/css; charset=utf-8"),
          "/cut.js": ("cut.js", "text/javascript; charset=utf-8"),
          "/cover.js": ("cover.js", "text/javascript; charset=utf-8"),
          "/card.js": ("card.js", "text/javascript; charset=utf-8")}
CARDS = ".cartes.json"               # cartes SD déjà synchronisées : nom, date, version des packs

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
    # ctime aussi : poser une marque garde la date de modification, et souvent la taille
    key = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    hit = _tags.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        tags = ID3(path)
        mark, state = (str(tags[k].text[0]) if k in tags else "" for k in ("TXXX:telmi_intro", f"TXXX:{LENGTH_TAG}"))
    except Exception:
        mark = state = ""
    tries, extra = parse_state(state)
    info = {"title": extract_title(path) or path.stem, "date": extract_date(path),
            "ad_missed": "introuvable" in mark or "non mesurée" in mark, "mark": mark,
            # Secondes en trop par rapport au flux, quand les retéléchargements n'y ont rien changé
            "extra": extra if tries >= MAX_TRIES and not mark.startswith(NO_AD) else 0}
    _tags[path] = (key, info)
    return info


def episode_key(path: Path) -> str:
    """Identifiant d'un épisode dans son dossier, stable quand les fichiers sont renumérotés."""
    return hashlib.sha1(match_key(path.stem).encode()).hexdigest()[:12]


def episode_url(uid: str, index: int, path: Path) -> str:
    return f"{uid}/{index}/{episode_key(path)}"


def find_episode(uid: str, index: str, key: str):
    """(pack, chemin du MP3) d'une adresse uid/section/épisode, ou None."""
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry or not index.isdigit() or int(index) >= len(sources(entry)):
        return None
    path = next((f for f in mp3s(sources(entry)[int(index)]) if episode_key(f) == key), None)
    return (entry, path) if path else None


def original_of(path: Path) -> Path:
    return DATA / ORIGINALS / path.parent.name / f"{episode_key(path)}.mp3"


def pending(entry: dict) -> int:
    """Nombre d'épisodes retouchés, dont le pack ne contient pas encore la nouvelle version."""
    zip_path = DATA / f"{pack_slug(entry['title'])}.zip"
    if not zip_path.is_file():
        return 0
    folders = [update.source_dir(s, DATA) for s in sources(entry)]
    return len(update.retouched([f for f in folders if f.is_dir()], zip_path))


def unsorted(source: dict, files: list, infos: list) -> list:
    """Les épisodes d'une section « reste » que personne n'a encore rangés ni laissés là."""
    if not source.get("others") or source.get("quiet"):
        return []
    placed = update.title_keys(source, update.ADDED)
    return [f for f, i in zip(files, infos) if title_key(i["title"]) not in placed]


def shelves(entry: dict, index: int) -> list:
    """Les autres sections où ranger un épisode : celles du même podcast, sinon la mise à jour ne
    l'y retrouverait pas."""
    here = sources(entry)[index]
    return [(i, s) for i, s in enumerate(sources(entry))
            if i != index and update.source_key(s) == update.source_key(here)]


def lock_text() -> str:
    return update.lock_text(DATA)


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
    run = {"downloads": [], "built": [], "ads": [], "errors": [], "state": "interrompue"}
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
        elif s.startswith(("Pub non mesurée", "Annonce possible")):
            tail = "ads"
        elif s.startswith("Épisodes non classés"):
            tail = ""   # l'accueil le voit dans les dossiers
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
            for n_src, src in enumerate(sources(entry)):
                hit = next((f for f in mp3s(src) if match_key(f.stem) == key[1]), None)
                if hit and (mp3_info(hit)["ad_missed"] or mp3_info(hit)["extra"]):
                    kind = "Pub non coupée" if mp3_info(hit)["ad_missed"] else "Annonce possible"
                    out.append((kind, f"{mp3_info(hit)['title']} ({pack})",
                                f"/episode/{episode_url(entry['uuid'], n_src, hit)}"))
                    break
    for entry in packs:
        for n_src, src in enumerate(sources(entry)):
            files = mp3s(src) if src.get("others") else []
            todo = unsorted(src, files, [mp3_info(f) for f in files])
            for f in todo[:ALERT_MAX]:
                out.append(("À ranger", f"{mp3_info(f)['title']} ({entry['title']})",
                            f"/episode/{episode_url(entry['uuid'], n_src, f)}"))
            if len(todo) > ALERT_MAX:
                out.append(("À ranger", f"{len(todo) - ALERT_MAX} de plus dans « {src['title']} » ({entry['title']})",
                            f"/pack/{entry['uuid']}"))
    return out


# --- Actions ---

def words(text: str) -> list:
    return [w.strip() for w in re.split(r"[,\n]", text) if w.strip()]


def read_source(params: dict):
    """(source, titre du podcast, image, épisodes) d'après les paramètres `radiofrance` ou `rss`."""
    if params.get("radiofrance"):
        if not re.fullmatch(r"[0-9a-f-]{36}", params["radiofrance"]):
            raise Refused("Identifiant Radio France invalide.")
        source = {"radiofrance": params["radiofrance"]}
    else:
        source = {"rss": params.get("rss", "").strip()}
        # urllib sait aussi lire file:// : n'accepter que le web
        if urlsplit(source["rss"]).scheme not in ("http", "https"):
            raise Refused("Il faut une adresse qui commence par http:// ou https://.")
    title, image, eps = next(iter(feeds({"title": params.get("nom", ""), **source}).values()))
    return source, title, image, eps


def apple_feed(url: str) -> dict:
    """Le flux RSS d'un podcast, d'après son lien Apple Podcasts."""
    m = re.search(r"/id(\d+)", urlsplit(url).path)
    if not m:
        raise Refused("Ce lien Apple Podcasts ne désigne pas un podcast. Copie celui de sa page.")
    country = re.match(r"/([a-z]{2})/", urlsplit(url).path)
    query = urlencode({"id": m[1], "country": country[1] if country else "fr"})
    try:
        with urllib.request.urlopen(f"https://itunes.apple.com/lookup?{query}", timeout=20) as resp:
            found = json.load(resp)["results"]
    except Exception as err:
        raise Refused(f"Apple Podcasts ne répond pas : {err}")
    if not found or not found[0].get("feedUrl"):
        raise Refused("Apple Podcasts ne donne pas l'adresse de ce podcast. Cherche son flux RSS sur le site de l'émission.")
    return {"rss": found[0]["feedUrl"]}


def cut_words(form: dict) -> list:
    return [" ".join(form["cut"].split())] if form.get("cut", "").strip() else []


def common_ending(titles: list) -> str:
    """La fin que partagent presque tous les titres (« … - Opération À Toute Vapeur »), ou rien."""
    ends = Counter()
    for t in titles:
        parts = t.split()
        ends.update({" ".join(parts[i:]) for i in range(1, len(parts))})
    often = [end for end, n in ends.items() if n >= max(3, .8 * len(titles)) and len(end) >= 8]
    return max(often, key=len, default="").strip(" -–—:,|·")


def add_entry(source: dict, title: str, include: list, exclude: list, cover: str = "podcast", cut: Optional[list] = None) -> dict:
    title = title.strip()
    if not normalize(title).strip() or not safe_folder_name(title).strip(". "):
        raise Refused("Il faut un titre.")
    entry = {"title": title, **source}
    if include:
        entry["include"] = include
    if exclude:
        entry["exclude"] = exclude
    if cover == "podcast":
        entry["cover"] = "podcast"
    if cut:
        entry["title_cut"] = cut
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


def edit_episode(path: Path, action: str, start: float = 0) -> None:
    """Coupe la pub d'un épisode, annule la coupe, ou note qu'il n'y a pas de pub. Sous le verrou
    d'update.py, qui pourrait sinon renommer le fichier au même moment."""
    original = original_of(path)
    try:
        with update.UpdateLock(DATA):
            if not path.is_file():
                raise Refused("Cet épisode vient d'être renommé. Recharge la page du pack.")
            if action == "cut":
                length = MP3(path).info.length
                if not 0.5 <= start <= length - 10:   # faux aussi pour nan
                    raise Refused("Le début doit être entre 0,5 s et 10 s avant la fin de l'épisode.")
                if not original.exists():
                    original.parent.mkdir(parents=True, exist_ok=True)
                    copy_whole(path, original)
                cut_manually(path, start)
            elif action == "undo":
                if not original.is_file():
                    raise Refused("L'épisode d'origine n'a pas été gardé.")
                copy_whole(original, path)   # nouvelle date : le pack sera régénéré
                original.unlink()
            else:
                mark_no_ad(path)
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")
    finally:
        _tags.pop(path, None)


def set_choice(source: dict, field: str, title: str, on: bool) -> None:
    left = [t for t in source.get(field, []) if title_key(t) != title_key(title)]
    if on:
        left.append(title)
    if left:
        source[field] = left
    else:
        source.pop(field, None)


def move_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dest)


def aside(source: dict) -> Path:
    return DATA / SET_ASIDE / update.source_dir(source, DATA).name


def excluded_file(source: dict, title: str) -> Optional[Path]:
    folder = aside(source)
    return next((f for f in folder.glob("*.mp3") if title_key(extract_title(f)) == title_key(title)), None) if folder.is_dir() else None


def sort_episode(uid: str, index: int, action: str, path: Optional[Path] = None, to: str = "", title: str = "") -> int:
    """Range un épisode dans une autre section (`move`), le laisse dans la section « reste »
    (`keep`), l'exclut du pack (`exclude`) ou l'y remet (`restore`). Renvoie sa section.
    Le fichier est déplacé tout de suite, le pack refait à la mise à jour suivante."""
    try:
        with update.UpdateLock(DATA), CONFIG_LOCK:
            current = entries()
            entry = next((x for x in current if x.get("uuid") == uid), None)
            if not entry or index >= len(sources(entry)):
                raise Refused("Ce pack n'existe plus.")
            source, moves, target = sources(entry)[index], [], index
            if action == "restore":
                if title_key(title) not in update.title_keys(source, update.EXCLUDED):
                    raise Refused("Cet épisode n'est pas exclu.")
                set_choice(source, update.EXCLUDED, title, False)
                # Fichier disparu : la prochaine mise à jour le téléchargera de nouveau
                if (old := excluded_file(source, title)):
                    moves.append((old, update.source_dir(source, DATA) / old.name))
            else:
                if not path.is_file():
                    raise Refused("Cet épisode vient d'être renommé. Recharge la page du pack.")
                title = extract_title(path)
            if action == "keep":
                if not source.get("others"):
                    raise Refused("Cet épisode est déjà dans un thème.")
                set_choice(source, update.ADDED, title, True)
            elif action == "exclude":
                if sum(len(mp3s(s)) for s in sources(entry)) < 2:
                    raise Refused("C'est le dernier épisode du pack. Retire plutôt le pack.")
                set_choice(source, update.EXCLUDED, title, True)
                moves.append((path, aside(source) / path.name))
            elif action == "move":
                target = int(to) if to.isdigit() else -1
                dest = dict(shelves(entry, index)).get(target)
                if dest is None:
                    raise Refused("Choisis une section.")
                if any(title_key(mp3_info(f)["title"]) == title_key(title) for f in mp3s(dest)):
                    raise Refused(f"Cet épisode est déjà dans « {dest['title']} ». Tu peux l'exclure d'ici.")
                set_choice(source, update.ADDED, title, False)
                set_choice(source, update.MOVED, title, True)
                for field in (update.MOVED, update.EXCLUDED):
                    set_choice(dest, field, title, False)
                set_choice(dest, update.ADDED, title, True)
                moved = update.source_dir(dest, DATA) / path.name
                moves.append((path, moved))
                if original_of(path).is_file():   # la coupe reste annulable
                    moves.append((original_of(path), original_of(moved)))
            if any(dest.exists() for _, dest in moves):
                raise Refused("Un fichier du même nom existe déjà à cet endroit.")
            if action != "keep":
                entry["rebuild"] = True
            done = []
            try:
                for src, dest in moves:
                    move_file(src, dest)
                    done.append((src, dest))
                write_json(update.CONFIG, current)
            except BaseException:
                for src, dest in reversed(done):
                    move_file(dest, src)
                raise
            return target
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")


# --- Sections d'un pack ---

FEED_MINUTES = 10
_feeds: dict = {}
# Ce qui passe du pack à sa première section quand on le découpe
SOURCE_FIELDS = ("radiofrance", "rss", "include", "exclude", "manual", "intro", "folder",
                 update.ADDED, update.MOVED, update.EXCLUDED)


def feeds(entry: dict) -> dict:
    """Les flux d'un pack, gardés quelques minutes, sous la forme du cache d'update.fetch."""
    out = {}
    for s in sources(entry):
        key = update.source_key(s)
        if key not in _feeds or time.time() - _feeds[key][0] > FEED_MINUTES * 60:
            try:
                _feeds[key] = (time.time(), update.fetch(s, {}))
            except (Exception, SystemExit) as err:
                raise Refused(f"Impossible de lire ce podcast : {err}")
        out[key] = _feeds[key][1]
    return out


_shows: dict = {}   # source → (nom, page) du podcast


def apple_page(title: str, feed: str) -> str:
    """La page Apple Podcasts d'un flux. Celle qu'annoncent les flux eux-mêmes est parfois morte."""
    query = urlencode({"term": title, "country": "fr", "media": "podcast", "limit": 25})
    with urllib.request.urlopen(f"https://itunes.apple.com/search?{query}", timeout=10) as resp:
        found = json.load(resp)["results"]
    return next((x.get("collectionViewUrl", "") for x in found if x.get("feedUrl") == feed), "")


def podcast_page(source: dict, cache: dict) -> tuple:
    """(nom, adresse) du podcast d'une source. Sans adresse si elle n'est pas connue."""
    key = update.source_key(source)
    if key not in _shows:
        name = update.fetch(source, cache)[0] or source["title"]
        try:
            if key[0] == "rss":
                url = apple_page(name, key[1])
            else:
                show = download_podcast.api_get(f"/shows/{key[1]}")["data"]["shows"]
                name, url = show["title"].strip(), show.get("path") or ""
        except Exception:   # le lien est un confort : la page s'affiche sans lui, et on réessaiera
            return name, ""
        _shows[key] = name, url if urlsplit(url).scheme in ("http", "https") else ""
    return _shows[key]


def podcast_link(entry: dict, index: int) -> str:
    """« Voir le podcast ». L'adresse n'est cherchée qu'au clic (/podcast/…), pour ne pas ralentir
    les pages qui listent plusieurs podcasts."""
    title = sources(entry)[index]["title"]
    return (f'<a href="/podcast/{entry["uuid"]}/{index}" target="_blank" rel="noopener" '
            f'aria-label="Voir le podcast de {e(title)}">Voir le podcast</a>')


def one_podcast(entry: dict) -> bool:
    return len({update.source_key(s) for s in sources(entry)}) == 1


def source_line(section: dict, cache: dict) -> str:
    """« Source : … », en tête de la page d'une section."""
    name, url = podcast_page(section, cache)
    host = "Radio France" if "radiofrance" in section else "flux RSS"
    link = f'<a href="{e(url)}" target="_blank" rel="noopener">{e(name)}</a>' if url else e(name)
    picky = any(section.get(k) for k in ("include", "exclude", "manual", "others", update.MOVED, update.EXCLUDED))
    return (f"<p>Source : podcast {link} ({host})."
            + ("" if picky else " Tous ses épisodes sont pris, les champs de mots-clés peuvent rester vides.") + "</p>")


def selection(entry: dict, cache: dict) -> list:
    """Pour chaque section, ses épisodes : {title_key: titre}."""
    out = []
    for s in sources(entry):
        skip = update.taken_by_siblings(s, sources(entry), cache) if s.get("others") else None
        out.append({title_key(x["title"]): x["title"]
                    for x in update.select_episodes(s, update.fetch(s, cache)[2], skip)})
    return out


def folder_name(source: dict) -> str:
    return update.source_dir(source, DATA).name


def files_by_key(folder: Path) -> dict:
    files = sorted(folder.glob("*.mp3")) if folder.is_dir() else []
    with ThreadPoolExecutor(12) as pool:
        return {title_key(i["title"]): f for f, i in zip(files, pool.map(mp3_info, files))}


def plan_moves(old: dict, new: dict, cache: dict) -> list:
    """Les déplacements [(fichier, destination)] pour que les dossiers suivent les sections de
    `new`. Rien n'est effacé ni retéléchargé : un épisode qui n'a plus de section va dans
    `.exclus/`, et en revient si une section le reprend. Un fichier que sa section ne prévoyait
    déjà pas (disparu du flux, par exemple) n'est pas touché tant qu'elle existe."""
    here = {folder_name(s): files_by_key(update.source_dir(s, DATA)) for s in sources(old)}
    # Les épisodes disparus du flux suivent aussi les mots-clés
    cache = dict(cache)
    for s in sources(old):
        title, cover, eps = cache[update.source_key(s)]
        known = {title_key(x["title"]) for x in eps}
        gone = [{"title": mp3_info(f)["title"]} for k, f in here[folder_name(s)].items() if k not in known]
        cache[update.source_key(s)] = (title, cover, eps + gone)
    before = {folder_name(s): sel for s, sel in zip(sources(old), selection(old, cache))}
    after = {folder_name(s): sel for s, sel in zip(sources(new), selection(new, cache))}
    # Deux sections de sources différentes ne s'échangent rien : les titres peuvent se ressembler
    kind = {folder_name(s): update.source_key(s) for s in sources(old) + sources(new)}
    moves, leaving = [], []
    present = {name: set() for name in after}
    for name, files in here.items():
        for key, f in files.items():
            if name in after and (key in after[name] or key not in before[name]):
                present[name].add(key)
            else:
                leaving.append((name, key, f))
    for name, key, f in leaving:
        to = next((n for n in after if kind[n] == kind[name] and key in after[n] and key not in present[n]), None)
        if to:
            present[to].add(key)
        moves.append((f, (DATA / to if to else DATA / SET_ASIDE / name) / f.name))
    for old_name in dict.fromkeys([*here, *after, *new.get("old_folders", [])]):
        for key, f in files_by_key(DATA / SET_ASIDE / old_name).items():
            to = next((n for n in after if key in after[n] and key not in present[n]
                       and kind.get(old_name, kind[n]) == kind[n]), None)
            if to:
                present[to].add(key)
                moves.append((f, DATA / to / f.name))
    return moves


def with_originals(moves: list) -> list:
    """Ajoute les originaux des épisodes coupés, pour que la coupe reste annulable."""
    return moves + [(original_of(a), original_of(b)) for a, b in moves
                    if original_of(a) != original_of(b) and original_of(a).is_file()]


def free_folder(name: str) -> str:
    used = {normalize(folder_name(s)) for x in entries() + removed_entries() for s in sources(x)}
    used |= {normalize(f) for x in entries() for f in x.get("old_folders", [])}
    n, folder = 1, name
    while normalize(folder) in used or any((DATA / folder).glob("*.mp3")):
        n += 1
        folder = f"{name} {n}"
    return folder


def episode_id(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def draft_section(entry: dict, index: Optional[int], form: dict, cache: dict, picks: Optional[set] = None):
    """(pack modifié, section) d'après le formulaire. `index` None : nouvelle section. `picks` :
    les épisodes cochés, ou None pour s'en tenir aux mots-clés et aux choix déjà faits."""
    entry = copy.deepcopy(entry)
    was = set()
    if index is not None:
        section = entry["sections"][index]
        section["folder"] = folder_name(section)   # le dossier ne suit pas un changement de titre
        was = set(selection(entry, cache)[index])
    else:
        if not entry.get("sections"):   # pack simple : ses épisodes deviennent la section « reste »
            folder = folder_name(entry)
            rest = {"title": form.get("rest", "").strip() or "Autres histoires"}
            rest.update({k: entry.pop(k) for k in SOURCE_FIELDS if k in entry})
            rest.update(folder=folder, others=True, quiet=True)
            entry["sections"] = [rest]
        listed = entry["sections"]
        n = form.get("source", "")
        base = listed[int(n)] if n.isdigit() and int(n) < len(listed) else listed[0]
        family = [s for s in listed if update.source_key(s) == update.source_key(base)]
        if not base.get("include") and not base.get("manual") and not any(s.get("others") for s in family):
            base.update(others=True, quiet=True)   # prenait tout : laisse la place à la nouvelle
        section = {"title": "", **{k: base[k] for k in ("radiofrance", "rss", "ads") if k in base}}
        if base.get("intro") and all(s.get("intro") == base["intro"] for s in family):
            section["intro"] = copy.deepcopy(base["intro"])
        section["folder"] = free_folder(safe_folder_name(f"{entry['title']} - {form.get('title', '').strip()}"))
        listed.append(section)
    section["title"] = form.get("title", "").strip()
    if not section.get("others"):
        include, exclude = words(form.get("include", "")), words(form.get("exclude", ""))
        # Sans mot-clé, une section prendrait tout le podcast : seulement si c'était déjà le cas
        by_hand = index is None or is_theme(section)
        for field, value in (("include", include), ("exclude", exclude)):
            section.pop(field, None)
            if value:
                section[field] = value
        if include:
            section.pop("manual", None)
        elif by_hand:
            section["manual"] = True
    # Place dans le menu : après la section dont on donne le dossier, ou en premier
    listed = entry["sections"]
    if "after" in form:
        listed.remove(section)
        at = next((i + 1 for i, s in enumerate(listed) if folder_name(s) == form["after"]), 0)
        listed.insert(at, section)
    if section.get("others"):
        return entry, section
    here = next(i for i, s in enumerate(listed) if s is section)
    episodes = {title_key(x["title"]): x for x in update.fetch(section, cache)[2]}
    if picks is not None:
        try:
            seen = float(form.get("seen") or "inf")
        except ValueError:
            raise Refused("Formulaire incomplet. Recharge la page.")
        matched = {title_key(x["title"]) for x in update.by_words(section, list(episodes.values()))}
        for key in selection(entry, cache)[here]:
            # Un épisode arrivé depuis l'affichage n'a pas pu être décoché
            if key in episodes and episode_id(key) not in picks and episodes[key]["timestamp"] <= seen:
                set_choice(section, update.ADDED, episodes[key]["title"], False)
                if key in matched:
                    set_choice(section, update.MOVED, episodes[key]["title"], True)
        chosen = selection(entry, cache)[here]
        for key, x in episodes.items():
            if episode_id(key) in picks and key not in chosen:
                for field in (update.MOVED, update.EXCLUDED):
                    set_choice(section, field, x["title"], False)
                set_choice(section, update.ADDED, x["title"], True)
    # Un épisode qui arrive dans cette section quitte celle où il était
    release(listed, section, was - set(selection(entry, cache)[here]))
    after = selection(entry, cache)
    for key, title in after[here].items():
        if key in was:
            continue
        for i, s in enumerate(listed):
            if i != here and key in after[i] and update.source_key(s) == update.source_key(section):
                set_choice(s, update.ADDED, title, False)
                if not s.get("others"):
                    set_choice(s, update.MOVED, title, True)
    return entry, section


def release(listed: list, section: dict, keys: set) -> None:
    """Des épisodes quittent `section` : celle d'où ils venaient peut les reprendre."""
    for s in listed:
        if s is not section and update.source_key(s) == update.source_key(section):
            for title in [t for t in s.get(update.MOVED, []) if title_key(t) in keys]:
                set_choice(s, update.MOVED, title, False)


def without_section(entry: dict, index: int, cache: dict) -> dict:
    entry = copy.deepcopy(entry)
    keys = set(selection(entry, cache)[index])
    gone = entry["sections"].pop(index)
    if not entry["sections"]:
        raise Refused("C'est la dernière section du pack. Retire plutôt le pack.")
    release(entry["sections"], gone, keys)
    entry.setdefault("old_folders", []).append(folder_name(gone))
    # Ce qui était exclu le reste, au lieu de revenir par la section « reste »
    rest = next((s for s in entry["sections"] if s.get("others") and update.source_key(s) == update.source_key(gone)), None)
    for title in gone.get(update.EXCLUDED, []) if rest else []:
        set_choice(rest, update.EXCLUDED, title, True)
    return entry


def change_sections(uid: str, check: str, change) -> None:
    """Applique `change(pack, flux) -> pack` et déplace les fichiers. `check` : les dossiers des
    sections au moment où la page a été affichée."""
    pack = next((x for x in entries() if x.get("uuid") == uid), None)
    if not pack:
        raise Refused("Ce pack n'existe plus.")
    cache = feeds(pack)   # avant de prendre le verrou : la lecture peut être longue
    try:
        with update.UpdateLock(DATA), CONFIG_LOCK:
            current = entries()
            at = next((i for i, x in enumerate(current) if x.get("uuid") == uid), None)
            if at is None or sections_state(current[at]) != check:
                raise Refused("Les sections ont changé entre-temps. Recharge la page.")
            new = change(current[at], cache)
            moves = with_originals(plan_moves(current[at], new, cache))
            if any(b.exists() for _, b in moves):
                raise Refused("Un fichier du même nom existe déjà à cet endroit.")
            new["rebuild"] = True
            current[at] = new
            done = []
            try:
                for a, b in moves:
                    move_file(a, b)
                    done.append((a, b))
                write_json(update.CONFIG, current)
            except BaseException:
                for a, b in reversed(done):
                    move_file(b, a)
                raise
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")


def sections_state(entry: dict) -> str:
    """Empreinte des sections : change dès qu'un titre, un mot ou un choix change."""
    return hashlib.sha1(json.dumps(sources(entry) if entry.get("sections") else "", sort_keys=True).encode()).hexdigest()[:12]


def save_section(uid: str, index: Optional[int], form: dict, picks: set) -> None:
    def change(entry: dict, cache: dict) -> dict:
        title = form.get("title", "").strip()
        if not normalize(title).strip() or not safe_folder_name(title).strip(". "):
            raise Refused("Il faut un titre.")
        new, section = draft_section(entry, index, form, cache, picks)
        if [normalize(s["title"]) for s in new["sections"]].count(normalize(title)) > 1:
            raise Refused(f"Il y a déjà une section « {title} ».")
        here = next(i for i, s in enumerate(new["sections"]) if s is section)
        if not selection(new, cache)[here]:
            raise Refused("Cette section serait vide. Coche des épisodes, ou change les mots-clés.")
        return new
    change_sections(uid, form.get("state", ""), change)


def add_intro(uid: str, index: int, path: Path, start: float, everywhere: bool) -> None:
    """Enregistre le générique repéré dans un épisode, pour sa section ou toutes celles du pack."""
    length = MP3(path).info.length
    if not 0 <= start <= length - SUITE_SECONDS:
        raise Refused(f"Le générique doit commencer au moins {SUITE_SECONDS} s avant la fin de l'épisode.")
    try:
        with update.UpdateLock(DATA), CONFIG_LOCK:
            current = entries()
            entry = next((x for x in current if x.get("uuid") == uid), None)
            if not entry or not path.is_file():
                raise Refused("Cet épisode n'existe plus. Recharge la page du pack.")
            source = sources(entry)[index]
            targets = [s for s in sources(entry) if update.source_key(s) == update.source_key(source)] if everywhere else [source]
            ref = update.new_ref_name(entry["title"] if everywhere else source["title"])
            save_reference(path, start, DATA / ref)
            for s in targets:
                update.add_intro_ref(s, ref)
            write_json(update.CONFIG, current)
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")


def remove_intro(uid: str, ref: str) -> None:
    """Ne cherche plus ce générique dans les prochains épisodes. Le fichier est gardé."""
    try:
        with update.UpdateLock(DATA), CONFIG_LOCK:
            current = entries()
            entry = next((x for x in current if x.get("uuid") == uid), None)
            hits = [s for s in sources(entry) if ref in update.intro_refs(s)] if entry else []
            if not hits:
                raise Refused("Ce générique n'existe pas.")
            for s in hits:
                left = [r for r in update.intro_refs(s) if r != ref]
                if left:
                    s["intro"] = left[0] if len(left) == 1 else left
                else:
                    del s["intro"]
            write_json(update.CONFIG, current)
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")


def intro_file(name: str) -> Optional[Path]:
    """Le son d'un générique déclaré : sa suite si on l'a (plus longue), sinon l'extrait."""
    for entry in entries():
        for s in sources(entry):
            for ref in update.intro_refs(s):
                path = DATA / ref
                if path.name == name and path.is_file():
                    return suite_path(path) if suite_path(path).is_file() else path
    return None


def copy_whole(src: Path, dest: Path) -> None:
    """Copie sans jamais laisser un `dest` incomplet (le nom temporaire n'est pas en .mp3)."""
    tmp = dest.with_name(f".{dest.name}.tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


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
        threading.Thread(target=wait_update, args=(RUN,), daemon=True).start()


def wait_update(run: subprocess.Popen) -> None:
    """Attend la fin d'update.py. Tué net (mémoire), il n'a pas pu retirer son verrou."""
    run.wait()
    lock = DATA / update.LOCK_NAME
    try:
        if lock.read_text().startswith(f"{socket.gethostname()} pid {run.pid} "):
            lock.unlink()
    except OSError:
        pass


# --- Cartes SD ---
# La copie est faite par le navigateur (card.js) ; ici, on lui dit quoi copier et on sert les fichiers.

_plans: dict = {}
PLAN_LOCK = threading.Lock()


def fingerprint(path: Path, size: int) -> str:
    """Empreinte d'un fichier : sa taille, plus son début, son milieu et sa fin. Lire les 14 Go
    en entier prendrait plusieurs minutes, et deux sons différents ne se confondent pas ainsi."""
    h, part = hashlib.sha1(str(size).encode()), 64 * 1024
    with open(path, "rb") as f:
        if size <= 3 * part:
            h.update(f.read())
        else:
            for pos in (0, (size - part) // 2, size - part):
                f.seek(pos)
                h.update(f.read(part))
    return h.hexdigest()[:20]


def generated_packs() -> list:
    """(entrée, dossier, metadata) des packs déjà générés."""
    found = []
    for entry in entries():
        folder = DATA / f"{update.pack_slug(entry['title'])}_pack"
        try:
            found.append((entry, folder, json.loads((folder / "metadata.json").read_text())))
        except (FileNotFoundError, ValueError):
            continue
    return found


def card_plan(uid: str) -> Optional[dict]:
    """Ce que doit contenir le pack sur la carte. Sons et images y sont nommés d'après leur
    contenu, et nodes.json est réécrit avec ces noms."""
    if lock_text():
        raise Refused("Une mise à jour est en cours. Attends qu'elle soit finie, puis recommence.")
    found = next((x for x in generated_packs() if x[2]["uuid"] == uid), None)
    if not found:
        return None
    _, folder, md = found
    stamp = (md["version"], (folder / "metadata.json").stat().st_mtime_ns)
    with PLAN_LOCK:
        if uid in _plans and _plans[uid]["stamp"] == stamp:
            return _plans[uid]
        paths = [(sub, p) for sub in ("audios", "images") for p in sorted((folder / sub).iterdir()) if not p.name.startswith(".")]

        def describe(item):
            size = item[1].stat().st_size
            return size, fingerprint(item[1], size) + item[1].suffix.lower()
        with ThreadPoolExecutor(12) as pool:
            infos = list(pool.map(describe, paths))
        names = {(sub, p.name): name for (sub, p), (_, name) in zip(paths, infos)}
        nodes = json.loads((folder / "nodes.json").read_text())
        used = set()
        for stage in nodes["stages"].values():
            for field, sub in (("audio", "audios"), ("image", "images")):
                if stage.get(field):
                    stage[field] = names[sub, stage[field]]
                    used.add((sub, stage[field]))
        files = {(sub, name): (p, size) for (sub, p), (size, name) in zip(paths, infos) if (sub, name) in used}
        for name in ("title.mp3", "title.png", "cover.png"):
            files["", name] = (folder / name, (folder / name).stat().st_size)
        _plans[uid] = {"stamp": stamp, "files": files, "public": {
            "version": int(md["version"]), "folder": update.telmi_dir_name(md),
            "files": [{"dir": sub, "name": name, "size": size} for (sub, name), (_, size) in files.items()],
            "nodes": json.dumps(nodes, ensure_ascii=False), "metadata": json.dumps(md, ensure_ascii=False, indent=2)}}
        return _plans[uid]


def card_file(uid: str, version: str, sub: str, name: str) -> Optional[Path]:
    plan = _plans.get(uid) or card_plan(uid)
    path, size = plan["files"].get(("" if sub == "racine" else sub, name), (None, 0)) if plan else (None, 0)
    if not path:
        return None
    try:   # le pack a pu être refait depuis que la page a demandé la liste
        same = str(plan["public"]["version"]) == version and path.stat().st_size == size and not lock_text() \
            and (path.parent if sub == "racine" else path.parent.parent).joinpath("metadata.json").stat().st_mtime_ns == plan["stamp"][1]
    except FileNotFoundError:
        same = False
    if not same:
        raise Refused("Ce pack vient d'être mis à jour. Attends la fin de la mise à jour, recharge la page et recommence.")
    return path


def cards() -> dict:
    path = DATA / CARDS
    return json.loads(path.read_text()) if path.is_file() else {}


def card_done(form: dict, packs: list) -> None:
    uid, name = form.get("id", ""), form.get("name", "").strip()[:60]
    if not re.fullmatch(r"[0-9a-f-]{36}", uid) or not name:
        raise Refused("Carte non reconnue.")
    versions = {m[1]: int(m[2]) for m in (re.fullmatch(r"([\w-]{1,64}):(\d{1,9})", x) for x in packs) if m}
    with CONFIG_LOCK:
        write_json(DATA / CARDS, {**cards(), uid: {"name": name, "last": datetime.now().isoformat(timespec="seconds"), "packs": versions}})


def page_cards() -> bytes:
    latest = {md["uuid"]: int(md["version"]) for _, _, md in generated_packs()}
    rows = ""
    for c in sorted(cards().values(), key=lambda c: c["name"].lower()):
        late = sum(v < latest.get(uid, 0) for uid, v in c["packs"].items())
        text = f"{plural(late, 'pack')} à copier" if late else "à jour"
        rows += f'<li><span>{e(c["name"])}<br><small>{text}</small></span><span>{day(datetime.fromisoformat(c["last"]))}</span></li>'
    known = f'<section><h2>Dernières copies</h2><ul class="rows">{rows}</ul></section>' if rows else ""
    if lock_text():
        return layout("Cartes", f"""<section class="narrow"><h1>Cartes</h1>
<p class="notice">Une mise à jour est en cours. La copie sur une carte sera possible quand elle sera finie.</p></section>{known}""", "cartes", refresh=True)
    return layout("Cartes", f"""<section class="narrow"><h1>Cartes</h1>
<p>Éteins la boîte, mets sa carte SD dans l'ordinateur, puis choisis la carte dans la fenêtre qui s'ouvre. Seuls les fichiers nouveaux sont copiés.</p>
<p><button type="button" id="pick" class="primary">Choisir la carte</button></p>
<div id="card" hidden>
<div class="stack"><label for="name">Nom de cette carte<input id="name" maxlength="60" autocomplete="off" placeholder="Le prénom de sa propriétaire"></label></div>
<h2>Packs</h2><ul class="rows" id="packs"></ul>
<p id="others"></p>
</div>
<p id="say" role="status"></p>
<progress id="bar" hidden></progress>
<div class="actions"><button type="button" id="copy" class="primary" disabled hidden>Copier</button>
<button type="button" id="stop" hidden>Arrêter</button></div>
</section>{known}<script src="/card.js" defer></script>""", "cartes")


def thumbnail(uid: str) -> Optional[bytes]:
    entry = next((x for x in entries() + removed_entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    # Une pochette choisie se voit tout de suite, sans attendre que le pack soit refait
    path = update.chosen_cover(entry, DATA) or DATA / f"{pack_slug(entry['title'])}_pack" / "cover.png"
    if not path.is_file():
        path = update.source_dir(sources(entry)[0], DATA) / "title.png"
    if not path.is_file():
        return None
    img = Image.open(path).convert("RGB")
    img.thumbnail((240, 240))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82)
    return out.getvalue()


def cover_url(entry: dict) -> str:
    """Le navigateur garde les vignettes une heure : l'adresse change avec la pochette."""
    return f"/cover/{entry['uuid']}?" + urlencode({"v": f"{entry.get('version', 0)}-{entry.get('cover', '')}"})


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
                                           ("cartes", "/cartes", "Cartes"),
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
        return (f'<li><a href="/pack/{entry["uuid"]}"><img src="{e(cover_url(entry))}" alt="" loading="lazy">'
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
    blocks, total, all_infos = [], 0, []
    with ThreadPoolExecutor(12) as pool:
        for n_src, src in enumerate(sources(entry)):
            files = mp3s(src)
            infos = list(pool.map(mp3_info, files))
            total += len(infos)
            all_infos += infos
            todo = set(unsorted(src, files, infos))
            rows = "".join(
                f'<li><span><a href="/episode/{episode_url(uid, n_src, f)}">{e(i["title"])}</a>'
                f'{" <span class=tag>Pub non coupée</span>" if i["ad_missed"] else ""}'
                f'{" <span class=tag>Annonce possible</span>" if i["extra"] else ""}'
                f'{" <span class=tag>À ranger</span>" if f in todo else ""}</span>'
                f'<time>{e(short_date(i["date"]))}</time></li>' for f, i in zip(files, infos))
            filt = ""
            if src.get("manual"):
                filt = "<p>Épisodes choisis à la main.</p>"
            elif src.get("others"):
                filt = "<p>Reçoit les épisodes qu'aucune autre section ne prend.</p>"
            else:
                if src.get("include"):
                    filt += f"<p>Seulement les titres contenant : {e(', '.join(src['include']))}</p>"
                if src.get("exclude"):
                    filt += f"<p>Sauf les titres contenant : {e(', '.join(src['exclude']))}</p>"
            if not one_podcast(entry):
                filt += f"<p>{podcast_link(entry, n_src)}</p>"
            content = filt + (f'<ol class="rows">{rows}</ol>' if rows else "<p>Aucun épisode téléchargé.</p>")
            if entry.get("sections"):
                opened = " open" if todo or any(i["ad_missed"] for i in infos) else ""
                blocks.append(f'<details{opened}><summary>{e(src["title"])} <span>{plural(len(infos), "épisode")}</span></summary>{content}</details>')
            else:
                blocks.append(content)
    origin = sorted({"Radio France" if "radiofrance" in s else urlsplit(s.get("rss", "")).hostname or "RSS"
                     for s in sources(entry)})
    busy = lock_text()
    n_edit = pending(entry)
    note = (f'<p class="notice">{plural(n_edit, "épisode")} modifié{"s" * (n_edit > 1)} depuis la dernière génération. '
            f'Le pack sera refait à la prochaine mise à jour, ou tout de suite avec « Mettre à jour ce pack ».</p>'
            if n_edit and not busy else "")
    if entry.get("rebuild") and not n_edit and not busy:
        note = ('<p class="notice">Ce pack a été modifié. Il sera refait à la prochaine '
                'mise à jour, ou tout de suite avec « Mettre à jour ce pack ».</p>')
    gone = "".join(
        f'<li><span>{e(t)}</span>'
        f'{"" if busy else button("/remettre-episode", "Remettre", {"uuid": uid, "section": n, "title": t})}</li>'
        for n, s in enumerate(sources(entry)) for t in s.get(update.EXCLUDED, []))
    if gone:
        blocks.append(f'<h2>Épisodes exclus</h2><p>Ils ne sont plus dans le pack. Leur fichier est gardé sur le NAS.</p><ul class="rows">{gone}</ul>')
    actions = "" if busy else (
        button("/lancer", "Mettre à jour ce pack", {"uuid": uid}, "primary")
        + f'<a class="button" href="/sections/{uid}">Sections</a>'
        + f'<a class="button" href="/titres/{uid}">Titres et pochette</a>'
        + f'<a class="button" href="/retirer/{uid}">Retirer</a>')
    body = (f'<section class="pack-head"><img src="{e(cover_url(entry))}" alt=""><div><h1>{e(entry["title"])}</h1>'
            f'<p>{plural(total, "épisode")}, version {entry.get("version", 0)}, source : {e(", ".join(origin))}'
            f'{". " + podcast_link(entry, 0) if one_podcast(entry) else ""}</p>'
            f'<div class="actions">{actions}</div></div></section>{note}<section>{"".join(blocks)}</section>{intro_block(entry, all_infos)}')
    return layout(entry["title"], body, "packs")


def page_episode(uid: str, index: str, key: str) -> Optional[bytes]:
    found = find_episode(uid, index, key)
    if not found:
        return None
    entry, path = found
    info, base = mp3_info(path), f"{uid}/{index}/{key}"
    length = MP3(path).info.length
    mark, note = info["mark"], ""
    if info["ad_missed"]:
        note = '<p><span class="tag">Pub non coupée</span> Le générique n\'a pas été reconnu dans cet épisode.</p>'
    elif mark.startswith("manuel 0 "):
        note = "<p>Vérifié : pas de pub au début.</p>"
    elif mark.startswith("manuel "):
        note = "<p>Pub coupée à la main.</p>"
    elif "générique entamé" in mark:
        note = "<p>Pas de pub : l'épisode commence en plein générique.</p>"
    elif mark.startswith("duree 0 "):
        note = "<p>Pas de pub : l'épisode fait la durée annoncée par le podcast.</p>"
    if info["extra"]:
        note += (f'<p><span class="tag">Annonce possible</span> Cet épisode dure {info["extra"]:.0f} s de plus que prévu, même après '
                 f'plusieurs téléchargements. Une annonce peut se trouver au début, au milieu ou à la fin.</p>')
    src = sources(entry)[int(index)]
    # Par défaut, comme les autres génériques du pack : partagé entre sections, ou non
    shared = len(sources(entry)) > 1 and any(s.get("intro") for s in sources(entry))
    scope = (f'<label class="check"><input type="checkbox" name="everywhere" value="1"{" checked" if shared else ""}> '
             f'Pour toutes les sections du pack, pas seulement « {e(src["title"])} »</label>' if len(sources(entry)) > 1 else "")
    left = [(i, f) for i, s in enumerate(sources(entry)) for f in mp3s(s) if f != path and mp3_info(f)["ad_missed"]]
    if left and not info["ad_missed"]:
        note += f'<p><a href="/episode/{episode_url(uid, *left[0])}">Épisode suivant à couper : {e(mp3_info(left[0][1])["title"])}</a></p>'
    undo = ""
    if original_of(path).is_file():
        undo = button(f"/annuler/{base}", "Annuler la coupe")
    waiting = [(i, f) for i, s in enumerate(sources(entry)) if s.get("others")
               for f in unsorted(s, mp3s(s), [mp3_info(x) for x in mp3s(s)])]
    to_sort = path in [f for _, f in waiting]
    if to_sort:
        note += '<p><span class="tag">À ranger</span> Aucun thème ne prévoit cet épisode. <a href="#ranger">Le ranger</a></p>'
    elif waiting:
        note += f'<p><a href="/episode/{episode_url(uid, *waiting[0])}">Épisode suivant à ranger : {e(mp3_info(waiting[0][1])["title"])}</a></p>'
    no_ad = button(f"/sans-pub/{base}", "Il n'y a pas de pub") if info["ad_missed"] or info["extra"] else ""
    # L'adresse du son change avec le fichier : le navigateur ne rejoue pas l'ancienne version
    version = path.stat().st_mtime_ns
    if lock_text():
        tools = '<p class="notice">Une mise à jour est en cours : la coupe sera possible quand elle sera finie.</p>'
    else:
        tools = f"""<h2>Couper la pub du début</h2>
<p>Écoute, et mets sur pause dès que l'histoire ou son générique commence. Tout ce qui précède sera coupé. Tu pourras annuler.</p>
<div class="actions" hidden data-js><button type="button" data-jump="-5">Reculer de 5 s</button>
<button type="button" data-jump="-1">Reculer de 1 s</button><button type="button" data-jump="10">Avancer de 10 s</button>
<button type="button" id="here">L'histoire commence ici</button></div>
<form method="post" action="/couper/{base}" class="stack">
<label for="start">Début de l'histoire, en secondes <span id="start-text" aria-live="polite"></span></label>
<div class="line"><button type="button" data-nudge="-0.5" hidden data-js>− 0,5 s</button>
<input id="start" name="start" type="number" min="0.5" max="{length - 10:.1f}" step="0.1" required inputmode="decimal">
<button type="button" data-nudge="0.5" hidden data-js>+ 0,5 s</button></div>
<div class="actions"><button type="button" id="listen" hidden data-js>Écouter le résultat</button>
<button class="primary" id="cut-button">Couper la pub</button></div>
<details><summary>C'est un générique qui revient dans d'autres épisodes ?</summary>
<p>Enregistre-le : la pub qui le précède sera coupée automatiquement dans les épisodes non reconnus et dans les prochains. Le début saisi au-dessus doit être celui du générique, pas de l'histoire.</p>
{scope}<div class="actions"><button formaction="/generique/{base}">Enregistrer ce générique</button></div></details></form>"""
    extra = f'<div class="actions">{no_ad}{undo}</div>' if (no_ad or undo) and not lock_text() else ""
    sorting = ""
    if not lock_text():
        others = shelves(entry, int(index))
        choice = ""
        if others:
            options = "".join(f'<option value="{i}">{e(s["title"])}</option>' for i, s in others)
            keep = f'<div class="actions">{button(f"/laisser/{base}", "Laisser ici")}</div>' if to_sort else ""
            choice = (f'<p>Il est dans « {e(src["title"])} ».</p>{keep}'
                      f'<form method="post" action="/ranger/{base}" class="stack"><label for="to">Ranger dans</label>'
                      f'<div class="line"><select id="to" name="to" required><option value="">Choisir une section</option>{options}</select>'
                      f'<button>Ranger</button></div></form>')
        sorting = (f'<h2 id="ranger">Place dans le pack</h2>{choice}<details><summary>Exclure cet épisode</summary>'
                   f'<p>Il disparaîtra du pack et ne sera plus téléchargé. Tu pourras le remettre depuis la page du pack.</p>'
                   f'{button(f"/exclure/{base}", "Exclure du pack")}</details>')
    script = "" if lock_text() else '<script src="/cut.js" defer></script>'
    body = f"""<section class="narrow"><p><a href="/pack/{uid}">{e(entry["title"])}</a></p>
<h1>{e(info["title"])}</h1>{note}<audio controls preload="metadata" src="/audio/{base}?v={version}"></audio>
{tools}{extra}{sorting}</section>{script}"""
    return layout(info["title"], body, "packs")


def page_sections(uid: str) -> Optional[bytes]:
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    cache = feeds(entry)
    chosen = selection(entry, cache)
    new = f"/section/{uid}/nouvelle"
    single = one_podcast(entry)
    show = f"<p>{podcast_link(entry, 0)}</p>" if single else ""
    busy = '<p class="notice">Une mise à jour est en cours : les sections seront modifiables quand elle sera finie.</p>' if lock_text() else ""
    if not entry.get("sections"):
        body = f"""<p>Ce pack n'a pas de sections : ses {plural(len(chosen[0]), "épisode")} sont dans une seule liste. En ajoutant une section, le menu demandera d'abord de choisir une section, puis un épisode. Les épisodes que tu ne choisis pas iront dans une section à part.</p>
<div class="actions"><a class="button primary" href="{new}">Découper en sections</a></div>"""
        return layout("Sections", f'<section class="narrow"><p><a href="/pack/{uid}">{e(entry["title"])}</a></p><h1>Sections</h1>{show}{busy}{body}</section>', "packs")
    rows = ""
    for i, (s, sel) in enumerate(zip(entry["sections"], chosen)):
        how = ("Le reste des épisodes" if s.get("others") else "Choisis à la main" if s.get("manual")
               else ", ".join(s.get("include", [])) or "Tout le podcast")
        extra = len(s.get(update.ADDED, [])) if not s.get("others") and not s.get("manual") else 0
        how += f", et {plural(extra, 'épisode')} à la main" if extra else ""
        rows += (f'<li><span><a href="/section/{uid}/{i}">{e(s["title"])}</a><br><small>{e(how[:160])}{"…" if len(how) > 160 else ""}'
                 f'{"" if single else " · " + podcast_link(entry, i)}</small></span>'
                 f'<span>{plural(len(sel), "épisode")}</span></li>')
    start = "" if entry.get("version") or lock_text() else button("/lancer", "Télécharger ce pack", {"uuid": uid})
    spare = spare_episodes(entry, cache, chosen)
    left = ""
    if spare:
        items = "".join(f'<li><span>{e(x["title"])}</span><time>{e(feed_date(x))}</time></li>' for x in spare[:15])
        left = (f'<h2>{plural(len(spare), "épisode")} dans aucune section</h2><p>Ils ne sont pas téléchargés. Voici les plus récents. '
                f'Pour en prendre, ajoute une section ou modifie celle qui leur convient.</p><ul class="rows">{items}</ul>')
    return layout("Sections", f"""<section class="narrow"><p><a href="/pack/{uid}">{e(entry["title"])}</a></p><h1>Sections</h1>{show}{busy}
<ol class="rows">{rows}</ol><div class="actions"><a class="button primary" href="{new}">Ajouter une section</a>{start}</div>{left}</section>""", "packs")


def is_theme(source: dict) -> bool:
    return bool(source.get("include") or source.get("manual")) and not source.get("others")


def feed_date(x: dict) -> str:
    return short_date(datetime.fromtimestamp(x["timestamp"]).strftime("%Y-%m-%d"))


def spare_episodes(entry: dict, cache: dict, chosen: list) -> list:
    """Les épisodes des flux du pack que ni lui ni un autre pack ne retiennent."""
    out = []
    for key, (_, _, eps) in cache.items():
        taken = set()
        for s, sel in zip(sources(entry), chosen):
            if update.source_key(s) == key:
                taken |= set(sel) | update.title_keys(s, update.EXCLUDED)
        for other in entries():
            if other.get("uuid") != entry.get("uuid"):
                for s in sources(other):
                    if update.source_key(s) == key:
                        taken |= {title_key(x["title"]) for x in update.select_episodes(s, eps)}
        out += [x for x in eps if title_key(x["title"]) not in taken]
    return sorted(out, key=lambda x: x["timestamp"], reverse=True)


def page_section(uid: str, which: str, form: Optional[dict] = None, picks: Optional[set] = None, error: str = "") -> Optional[bytes]:
    """Formulaire d'une section, avec les épisodes qu'elle prendrait. `form` : ce qui vient d'être
    saisi (bouton « Voir les épisodes »), sinon la section telle qu'elle est."""
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    old = entry.get("sections", []) if entry else []
    if not entry or not (which == "nouvelle" or which.isdigit() and int(which) < len(old)):
        return None
    index = None if which == "nouvelle" else int(which)
    cache = feeds(entry)
    if form is None and index is not None:
        s = old[index]
        form = {"title": s["title"], "include": ", ".join(s.get("include", [])), "exclude": ", ".join(s.get("exclude", []))}
    elif form is None:
        # Les mots écartés par toutes les autres sections (bandes-annonces…) valent sûrement ici
        common = [w for w in (sources(entry)[0].get("exclude") or [])
                  if all(w in s.get("exclude", []) for s in sources(entry))]
        form = {"title": "", "include": "", "exclude": ", ".join(common)}
    if "after" not in form:
        if index is None:   # avant la section « reste », qui se met d'habitude en dernier
            before = [s for s in old if not s.get("others")]
            form["after"] = folder_name(before[-1]) if before else ""
        else:
            form["after"] = folder_name(old[index - 1]) if index else ""
    new, section = draft_section(entry, index, form, cache, picks)
    here = next(i for i, s in enumerate(new["sections"]) if s is section)
    rest = bool(section.get("others"))
    state = sections_state(entry)
    shows = {}
    for s in sources(entry):
        shows.setdefault(update.source_key(s), []).append(s["title"])
    source = ""
    if index is None and len(shows) > 1:
        opts = "".join(f'<option value="{i}"{" selected" if form.get("source") == str(i) else ""}>{e(cache[update.source_key(s)][0] or s["title"])}</option>'
                       for i, s in enumerate(old) if s["title"] == shows[update.source_key(s)][0])
        source = f'<label for="source">Podcast<select id="source" name="source">{opts}</select></label>'
    split = ('<label>Titre de la section pour les autres épisodes'
             f'<input name="rest" value="{e(form.get("rest") or "Autres histoires")}" required></label>' if not old else "")
    others = [s for i, s in enumerate(old) if i != index]
    places = '<option value="">En premier</option>' + "".join(
        f'<option value="{e(folder_name(s))}"{" selected" if folder_name(s) == form["after"] else ""}>Après « {e(s["title"])} »</option>' for s in others)
    place = f'<label for="after">Place dans le menu<select id="after" name="after">{places}</select></label>' if old else ""
    fields = "" if rest else f"""<label>Prendre les titres contenant (mots séparés par des virgules)<input name="include" value="{e(form.get('include', ''))}"></label>
<label>Sauf les titres contenant<input name="exclude" value="{e(form.get('exclude', ''))}"></label>
<div class="actions"><button name="do" value="test" formnovalidate>Voir les épisodes</button></div>"""

    lists = ""
    eps = update.fetch(section, cache)[2]
    if rest:
        n = len(selection(new, cache)[here])
        lists = f"<p>Cette section reçoit tous les épisodes qu'aucune autre ne prend : {plural(n, 'épisode')} aujourd'hui.</p>"
    else:
        was = selection(entry, cache)
        now = selection(new, cache)[here]
        owner, have = {}, set()
        for i, s in enumerate(sources(entry)):
            if update.source_key(s) == update.source_key(section):
                have |= set(files_by_key(update.source_dir(s, DATA)))
                for key in was[i]:
                    owner.setdefault(key, (i, s))
        for name in {folder_name(s) for s in new["sections"]} | set(entry.get("old_folders", [])):
            have |= set(files_by_key(DATA / SET_ASIDE / name))   # gardé de côté : il reviendra
        # « hand » : coché à la main, à garder si les mots-clés changent
        matched = {title_key(x["title"]) for x in update.by_words(section, eps)}
        spare = {title_key(x["title"]) for x in spare_episodes(entry, cache, was)}

        def row(x: dict, checked: bool) -> str:
            key = title_key(x["title"])
            i, s = owner.get(key, (None, None))
            tag = ""
            if s is not None and i != index and old:
                tag = f' <span class="tag">{"vient de" if checked else "dans"} « {e(s["title"])} »</span>'
            elif s is None and key not in spare and checked:
                tag = ' <span class="tag">déjà dans un autre pack, ou exclu</span>'
            if checked and key not in have:
                tag += ' <span class="tag">à télécharger</span>'
            return (f'<li><label class="check"><input type="checkbox" name="{"pick" if key in matched else "hand"}" value="{episode_id(key)}"{" checked" if checked else ""}>'
                    f'<span>{e(x["title"])}{tag}</span></label><time>{e(feed_date(x))}</time></li>')

        inside, outside, seen_keys = [], [], set()
        for x in eps:
            key = title_key(x["title"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if key in now:
                inside.append(row(x, True))
            # Ceux d'un thème ne sont pas proposés : on les prend par un mot-clé, ou depuis leur page
            elif key in spare or key in owner and (owner[key][0] == index or not is_theme(owner[key][1])):
                outside.append(row(x, False))
        newest = max((x["timestamp"] for x in eps), default=0)
        lists = f'<input type="hidden" name="seen" value="{newest}"><h2>{plural(len(inside), "épisode")} dans cette section</h2>'
        lists += (f'<p>Décoche ceux que tu ne veux pas ici.</p><ul class="rows">{"".join(inside)}</ul>' if inside
                  else "<p>Donne des mots-clés, ou coche des épisodes ci-dessous.</p>")
        if outside:
            lists += (f'<details{"" if inside else " open"}><summary>Ajouter à la main <span>{plural(len(outside), "épisode")}</span></summary>'
                      f'<ul class="rows">{"".join(outside)}</ul></details>')
    remove = (f'<h2>Supprimer</h2><div class="actions"><a class="button" href="/section-supprimer/{uid}/{index}">Supprimer cette section</a></div>'
              if index is not None and len(old) > 1 else "")
    title = "Nouvelle section" if index is None else old[index]["title"]
    save = "" if lock_text() else '<button class="primary" name="do" value="save">Enregistrer la section</button>'
    return layout(title, f"""<section class="narrow"><p><a href="/sections/{uid}">Sections de {e(entry["title"])}</a></p><h1>{e(title)}</h1>
{f'<p class="notice" role="alert">{e(error)}</p>' if error else ''}{'' if save else '<p class="notice">Une mise à jour est en cours : tu pourras enregistrer quand elle sera finie.</p>'}
{'' if source else source_line(section, cache)}
<form method="post" class="stack"><input type="hidden" name="state" value="{state}">
<label>Titre, lu à voix haute par la boîte<input name="title" value="{e(form.get('title', ''))}" required></label>
{source}{split}{place}{fields}<div>{lists}</div><div class="actions">{save}<a class="button" href="/sections/{uid}">Annuler</a></div></form>{remove}</section>""", "packs")


def page_section_remove(uid: str, which: str) -> Optional[bytes]:
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry or not which.isdigit() or int(which) >= len(entry.get("sections", [])):
        return None
    index, cache = int(which), feeds(entry)
    section, new = entry["sections"][index], without_section(entry, int(which), cache)
    titles = {folder_name(s): s["title"] for s in new["sections"]}
    leaving = [(a, b) for a, b in plan_moves(entry, new, cache) if a.parent.name == folder_name(section) and a.parent.parent == DATA]
    where: dict = {}
    for a, b in leaving:
        where.setdefault(titles.get(b.parent.name) if b.parent.parent == DATA else None, []).append(mp3_info(a)["title"])
    text = ""
    for name, eps in sorted(where.items(), key=lambda x: x[0] is None):
        go = "ira" if len(eps) == 1 else "iront"
        head = f"{plural(len(eps), 'épisode')} {go} dans « {name} »" if name else f"{plural(len(eps), 'épisode')} ne {'sera' if len(eps) == 1 else 'seront'} plus dans le pack"
        text += f'<details><summary>{e(head)}</summary><ul class="rows">{"".join(f"<li>{e(t)}</li>" for t in eps)}</ul></details>'
    form = "" if lock_text() else button(f"/section-supprimer/{uid}/{index}", "Supprimer la section", {"state": sections_state(entry)}, "primary")
    return layout("Supprimer", f"""<section class="narrow"><h1>Supprimer « {e(section['title'])} » ?</h1>
<p>Aucun fichier n'est effacé : ceux qui sortent du pack sont gardés sur le NAS, et reviendront si une section les reprend.</p>{text}
<div class="actions">{form}<a class="button" href="/section/{uid}/{index}">Annuler</a></div></section>""", "packs")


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


def intro_name(path: Path) -> str:
    m = re.match(r"^(.*) (\d{4}-\d{2}-\d{2} \d{6})$", path.stem)
    return f"{m[1]}, ajouté {day(datetime.strptime(m[2], '%Y-%m-%d %H%M%S'))}" if m else path.stem


def intro_block(entry: dict, infos: list) -> str:
    """« Pub du début », en bas de la page d'un pack : ses génériques, et comment en ajouter un."""
    marks = [i["mark"] for i in infos]
    rows = ""
    for ref in dict.fromkeys(r for s in sources(entry) for r in update.intro_refs(s)):
        path = DATA / ref
        if path.is_file():
            rid = ref_id(path)
            n = sum(m.startswith(rid) and "introuvable" not in m for m in marks)
            player = f'<audio controls preload="none" src="/extrait/{quote(path.name)}"></audio>'
            text = f"{plural(n, 'épisode')} reconnu{'s' * (n > 1)}"
        else:
            player, text = "", "Fichier absent"
        used = [s["title"] for s in sources(entry) if ref in update.intro_refs(s)]
        where = f", {'toutes les sections' if len(used) == len(sources(entry)) else e(', '.join(used))}" if entry.get("sections") else ""
        remove = "" if lock_text() else (
            f'<details><summary>Ne plus le chercher</summary><p>Les prochains épisodes ne seront plus coupés sur ce générique. Les épisodes déjà coupés ne changent pas.</p>'
            f'{button("/generique-retirer", "Confirmer", {"uuid": entry["uuid"], "ref": ref})}</details>')
        rows += (f'<li class="intro"><div><strong>{e(intro_name(path))}</strong><p>{text}{where}</p>{player}</div>{remove}</li>')
    how = "ouvre un épisode, repère le début du générique, puis choisis « C'est un générique qui revient dans d'autres épisodes ? »."
    if rows:
        return (f'<section id="pub"><h2>Pub du début</h2><p>Tout ce qui précède ces génériques est coupé quand un épisode arrive. '
                f'Pour en ajouter un, {how}</p><ul class="rows">{rows}</ul></section>')
    return (f'<section id="pub"><details><summary>Ce podcast commence par une pub ?</summary><p>Enregistre son générique : ce qui le précède '
            f'sera coupé dans tous les épisodes. Pour ça, {how}</p></details></section>')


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
                   "<p>Aucun podcast Radio France ne correspond. Pour un autre podcast, colle son lien Apple Podcasts ou l'adresse de son flux RSS.</p>")
    return layout("Ajouter", f"""<section class="narrow"><h1>Ajouter un podcast</h1>
<form action="/ajouter" class="stack"><label for="q">Nom d'un podcast Radio France, lien Apple Podcasts ou adresse d'un flux RSS</label>
<div class="line"><input id="q" name="q" value="{e(query)}" required autofocus><button class="primary">Chercher</button></div></form>
{results}</section>""", "ajouter")


_thumbnails: dict = {}
DECODE = threading.Semaphore(2)


def remote_thumbnail(url: Optional[str]) -> Optional[bytes]:
    if not url or urlsplit(url).scheme not in ("http", "https"):
        return None
    if url not in _thumbnails:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as resp:
                data = resp.read(20_000_000)
            with DECODE:   # une pochette de 3000 × 3000 prend 27 Mo une fois ouverte
                img = Image.open(io.BytesIO(data))
                img.draft("RGB", (240, 240))
                img = img.convert("RGB")
                img.thumbnail((240, 240))
        except Exception:
            return None
        out = io.BytesIO()
        img.save(out, "JPEG", quality=82)
        if len(_thumbnails) > 200:
            _thumbnails.clear()
        _thumbnails[url] = out.getvalue()
    return _thumbnails[url]


def cover_choice(source: dict, image: Optional[str], kept: list, chosen: str) -> str:
    """Pochette du podcast, ou de l'épisode le plus récent si elle est différente."""
    show = urlencode(source)
    one = f'<img src="/pochette?{show}" alt="Pochette du podcast" width="120" height="120">'
    last = kept[0]["image_url"] if kept else None
    if not last or last == image or remote_thumbnail(last) in (None, remote_thumbnail(image)):
        return f'<div class="covers"><div>{one}</div></div><input type="hidden" name="cover" value="podcast">'
    other = f'<img src="/pochette?{show}&amp;{urlencode({"episode": episode_id(title_key(kept[0]["title"]))})}" alt="" width="120" height="120">'
    def option(value, img, text):
        return f'<label><input type="radio" name="cover" value="{value}"{" checked" if chosen == value else ""}>{img}<span>{text}</span></label>'
    return (f'<fieldset class="covers"><legend>Pochette du pack</legend>{option("podcast", one, "Celle du podcast")}'
            f'{option("episode", other, "Celle du dernier épisode")}</fieldset>')


def cut_field(cut: str) -> str:
    return (f'<label>Texte à retirer des titres (facultatif)<input name="cut" value="{e(cut)}">'
            f'<span>Il ne sera ni lu ni affiché par la boîte.</span></label>')


def feed_cover(params: dict) -> Optional[bytes]:
    """La pochette d'un podcast pas encore ajouté : le navigateur ne charge que nos images."""
    _, _, url, eps = read_source(params)
    if params.get("episode"):
        url = next((x["image_url"] for x in eps if episode_id(title_key(x["title"])) == params["episode"]), None)
    return remote_thumbnail(url)


def page_preview(params: dict, error: str = "") -> bytes:
    source, show, image, eps = read_source(params)
    show = html.unescape(show)
    include, exclude = words(params.get("include", "")), words(params.get("exclude", ""))
    # Une rediffusion au même titre n'est gardée qu'une fois
    kept = list({title_key(x["title"]): x for x in reversed(filter_episodes(eps, include, exclude))}.values())[::-1]
    same = [x["title"] for x in entries() if any(s.get(k) == v for s in sources(x) for k, v in source.items())]
    key, value = next(iter(source.items()))
    # Premier affichage : on propose la fin commune à tous les titres
    cut = params["cut"] if "cut" in params else "" if "title" in params else common_ending([x["title"] for x in kept])
    cover = params.get("cover") or ("episode" if include else "podcast")
    warn = f'<p class="notice">Cette source alimente déjà {e(", ".join(same))}. Filtre les épisodes pour ne pas les avoir en double.</p>' if same else ""
    rows = "".join(f'<li><span>{e(short_title(x["title"], [cut]))}</span><time>{e(short_date(datetime.fromtimestamp(x["timestamp"]).strftime("%Y-%m-%d")))}</time></li>'
                   for x in kept[:200])
    more = f"<p>Et {len(kept) - 200} autres.</p>" if len(kept) > 200 else ""
    return layout("Ajouter", f"""<section class="narrow"><h1>{e(show or 'Nouveau podcast')}</h1>
{f'<p class="notice" role="alert">{e(error)}</p>' if error else ''}{warn}
<form method="post" action="/ajouter" class="stack">
<input type="hidden" name="{key}" value="{e(value)}"><input type="hidden" name="nom" value="{e(show)}">
<label>Titre du pack, lu à voix haute par la boîte<input name="title" value="{e(params.get('title') or show)}" required></label>
{cover_choice(source, image, kept, cover)}
<label>Garder seulement les titres contenant (facultatif, mots séparés par des virgules)<input name="include" value="{e(', '.join(include))}"></label>
<label>Écarter les titres contenant (facultatif)<input name="exclude" value="{e(', '.join(exclude))}" placeholder="bande-annonce"></label>
{cut_field(cut)}
<div class="actions"><button formmethod="get" formaction="/ajouter/apercu" formnovalidate>Mettre à jour la liste</button></div>
<div class="actions"><button class="primary" name="go" value="now">Ajouter et télécharger</button>
<button name="go" value="sections">Ajouter et découper en sections</button></div></form>
<h2>{plural(len(kept), 'épisode')} sur {len(eps)}</h2><ol class="rows">{rows}</ol>{more}</section>""", "ajouter")


MAX_COVERS = 24


def cover_options(entry: dict, cache: dict, kept: list) -> list:
    """[(clé, adresse, légende, vient d'un épisode)] : les images des podcasts du pack, puis celles
    de ses épisodes, du plus récent au plus ancien. La page ne renvoie que la clé, jamais d'adresse."""
    found, seen = [], set()

    def add(url, text, episode):
        if url and url not in seen:
            seen.add(url)
            found.append((hashlib.sha1(url.encode()).hexdigest()[:12], url, text, episode))
    shows = {update.source_key(s): s for s in sources(entry)}
    for key, source in shows.items():
        add(update.fetch(source, cache)[1], "Pochette du podcast" if len(shows) == 1 else source["title"], False)
    for x in sorted(kept, key=lambda x: x["timestamp"], reverse=True):
        add(x["image_url"], short_title(x["title"], entry.get("title_cut")), True)
    return found


def kept_episodes(entry: dict, cache: dict) -> list:
    return [x for s, chosen in zip(sources(entry), map(set, selection(entry, cache)))
            for x in update.fetch(s, cache)[2] if title_key(x["title"]) in chosen]


def option_image(uid: str, key: str) -> Optional[str]:
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    cache = feeds(entry)
    return next((o[1] for o in cover_options(entry, cache, kept_episodes(entry, cache)) if o[0] == key), None)


def cover_picker(entry: dict, options: list) -> str:
    uid = entry["uuid"]

    def option(value, src, text, checked=False):
        return (f'<label><input type="radio" name="cover" value="{value}"{" checked" if checked else ""}>'
                f'<img src="{e(src)}" alt="" width="120" height="120" loading="lazy"><span>{e(text)}</span></label>')
    shows = "".join(option(k, f"/pochette/{uid}/{k}", text) for k, _, text, episode in options if not episode)
    episodes = [o for o in options if o[3]]
    more = "".join(option(k, f"/pochette/{uid}/{k}", text) for k, _, text, _ in episodes[:MAX_COVERS])
    if more:
        rest = f"<p>Les {MAX_COVERS} plus récentes.</p>" if len(episodes) > MAX_COVERS else ""
        more = f'<details><summary>Prendre l\'image d\'un épisode</summary>{rest}<div class="covers">{more}</div></details>'
    auto = ('<label class="check"><input type="radio" name="cover" value="auto"><span>Revenir au choix automatique</span></label>'
            if entry.get("cover") not in (None, "podcast") else "")
    return (f'<fieldset class="pick"><legend>Pochette du pack</legend><div class="covers">'
            f'{option("keep", cover_url(entry), "Garder celle-ci", True)}{shows}</div>{more}{auto}'
            f'<label>Ou importer une image<input type="file" name="file" accept="image/jpeg,image/png,image/webp">'
            f'<span id="file-note">Carrée de préférence. Elle passe avant le choix du dessus.</span></label>'
            f'<canvas id="preview" hidden></canvas></fieldset>')


def clean_cover(data: bytes) -> bytes:
    """Une image reçue, refaite en JPEG de taille raisonnable : rien d'autre n'arrive sur le NAS."""
    try:
        with DECODE:
            img = Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP"))
            if img.width * img.height > 50_000_000:
                raise Refused("Cette image est trop grande. Réduis-la, puis recommence.")
            img = ImageOps.exif_transpose(img)
            if "A" in img.getbands() or "transparency" in img.info:   # fond transparent : blanc
                img = img.convert("RGBA")
                white = Image.new("RGBA", img.size, "white")
                img = Image.alpha_composite(white, img)
            img = img.convert("RGB")
            img.thumbnail((1200, 1200), Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, "JPEG", quality=92)
    except Refused:
        raise
    except Exception:
        raise Refused("Ce fichier n'est pas une image JPEG, PNG ou WebP lisible.")
    return out.getvalue()


def fetch_cover(url: str) -> bytes:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as resp:
            return resp.read(20_000_000)
    except Exception:
        raise Refused("Cette pochette n'a pas pu être téléchargée. Réessaie, ou importe une image.")


def page_titles(uid: str) -> Optional[bytes]:
    """Réglages d'un pack déjà ajouté : texte à retirer des titres, et pochette."""
    entry = next((x for x in entries() if x.get("uuid") == uid), None)
    if not entry:
        return None
    cache = feeds(entry)
    kept = kept_episodes(entry, cache)
    cut = ", ".join(entry.get("title_cut", []))
    found = common_ending([x["title"] for x in kept]) if not cut else ""
    hint = f"<p>Presque tous les titres finissent par « {e(found)} ».</p>" if found else ""
    cover = cover_picker(entry, cover_options(entry, cache, kept))
    busy = lock_text()
    end = ('<p class="notice">Une mise à jour est en cours : tu pourras enregistrer quand elle sera finie.</p>' if busy
           else '<div class="actions"><button class="primary" id="save">Enregistrer</button></div>')
    return layout("Titres et pochette", f"""<section class="narrow"><p><a href="/pack/{uid}">{e(entry["title"])}</a></p>
<h1>Titres et pochette</h1><form method="post" action="/titres/{uid}" enctype="multipart/form-data" class="stack">{hint}{cut_field(cut)}{cover}{end}</form></section><script src="/cover.js" defer></script>""", "packs")


def save_titles(uid: str, cut: list, cover: str, file: bytes = b"") -> None:
    image = b""
    if file:
        image = clean_cover(file)
    elif cover not in ("", "keep", "auto"):
        url = option_image(uid, cover)
        if not url:
            raise Refused("Cette pochette n'est plus proposée. Recharge la page.")
        image = clean_cover(fetch_cover(url))
    try:
        with update.UpdateLock(DATA), CONFIG_LOCK:
            current = entries()
            entry = next((x for x in current if x.get("uuid") == uid), None)
            if not entry:
                raise Refused("Ce pack n'existe pas.")
            before = copy.deepcopy(entry)
            entry.pop("title_cut", None)
            if cut:
                entry["title_cut"] = cut
            if image:
                name = f"{uid}-{hashlib.sha1(image).hexdigest()[:8]}.jpg"
                path = DATA / update.COVERS / name
                path.parent.mkdir(exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(image)
                os.replace(tmp, path)
                entry["cover"] = name
            elif cover == "auto":
                entry.pop("cover", None)
            if entry != before:
                if entry.get("version"):
                    entry["rebuild"] = True
                write_json(update.CONFIG, current)
    except SystemExit:
        raise Refused("Une mise à jour est en cours. Réessaie quand elle sera finie.")


def page_message(title: str, text: str) -> bytes:
    return layout(title, f'<section class="narrow"><h1>{e(title)}</h1><p>{e(text)}</p><p><a href="/">Retour aux packs</a></p></section>')


# --- Serveur ---

MAX_UPLOAD = 1_000_000   # comme client_max_body_size du vhost ; cover.js réduit l'image avant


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
                         "default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; "
                         "media-src 'self'; connect-src 'self'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_audio(self, path: Path, ctype: str = "audio/mpeg"):
        """Envoie un MP3, par morceaux si on le demande : sans ça, pas de déplacement dans le
        lecteur, et Safari refuse de lire."""
        size = path.stat().st_size
        first, last, status = 0, size - 1, 200
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if asked and (asked[1] or asked[2]):
            if asked[1]:
                first = int(asked[1])
                last = min(int(asked[2]), last) if asked[2] else last
            else:
                first = max(0, size - int(asked[2]))
            if first > last:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Cache-Control", "private, max-age=3600")
        if status == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(first)
            left = last - first + 1
            while left > 0 and (chunk := f.read(min(left, 256 * 1024))):
                self.wfile.write(chunk)
                left -= len(chunk)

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
        except (BrokenPipeError, ConnectionResetError):   # lecture arrêtée par le navigateur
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
        if url.path in STATIC:
            name, ctype = STATIC[url.path]
            return self.reply((Path(__file__).parent / name).read_bytes(), ctype=ctype, cache="max-age=300")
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
        elif parts[0] == "episode" and len(parts) == 4:
            page = page_episode(*parts[1:])
        elif parts[0] == "audio" and len(parts) == 4:
            if found := find_episode(*parts[1:]):
                return self.send_audio(found[1])
        elif parts == ["cartes"]:
            page = page_cards()
        elif parts == ["cartes.json"]:
            packs = [{"uuid": md["uuid"], "title": entry["title"], "version": int(md["version"]),
                      "folder": update.telmi_dir_name(md)} for entry, _, md in generated_packs()]
            return self.reply(json.dumps({"packs": packs}).encode(), ctype="application/json")
        elif parts[0] in ("carte-pack", "carte-fichier"):
            try:
                if len(parts) == 2 and (plan := card_plan(parts[1])):
                    return self.reply(json.dumps(plan["public"]).encode(), ctype="application/json")
                if len(parts) == 5 and (path := card_file(*parts[1:])):
                    return self.send_audio(path, "application/octet-stream")
            except Refused as err:   # lu par card.js, pas par une personne
                return self.reply(str(err).encode(), 409, "text/plain; charset=utf-8")
        elif parts[0] == "extrait" and len(parts) == 2:
            if wav := intro_file(unquote(parts[1])):
                return self.send_audio(wav, "audio/wav")
        elif parts[0] == "podcast" and len(parts) == 3:
            entry = next((x for x in entries() if x.get("uuid") == parts[1]), None)
            if entry and parts[2].isdigit() and int(parts[2]) < len(sources(entry)):
                source = sources(entry)[int(parts[2])]
                if to := podcast_page(source, feeds({"title": source["title"], **{k: source[k] for k in ("radiofrance", "rss") if k in source}}))[1]:
                    return self.redirect(to)
                return self.reply(page_message("Page introuvable", "L'adresse de ce podcast n'a pas été trouvée. Réessaie plus tard."), 404)
        elif parts[0] == "sections" and len(parts) == 2:
            page = page_sections(parts[1])
        elif parts[0] == "section" and len(parts) == 3:
            page = page_section(*parts[1:])
        elif parts[0] == "section-supprimer" and len(parts) == 3:
            page = page_section_remove(*parts[1:])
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
        elif parts == ["pochette"]:
            if img := feed_cover(params):
                return self.reply(img, ctype="image/jpeg", cache="private, max-age=600")
        elif parts[0] == "pochette" and len(parts) == 3:
            if img := remote_thumbnail(option_image(*parts[1:])):
                return self.reply(img, ctype="image/jpeg", cache="private, max-age=3600")
        elif parts[0] == "titres" and len(parts) == 2:
            page = page_titles(parts[1])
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
        if host == "podcasts.apple.com":
            return apple_feed(url)
        return {"rss": url}

    @staticmethod
    def preview_section(uid: str, which: str, form: dict, picks: set) -> Optional[bytes]:
        """« Voir les épisodes » : ce que prennent les mots-clés, plus ce qui est coché à la main."""
        entry = next((x for x in entries() if x.get("uuid") == uid), None)
        if not entry or not (which == "nouvelle" or which.isdigit() and int(which) < len(entry.get("sections", []))):
            return None
        cache = feeds(entry)
        new, section = draft_section(entry, None if which == "nouvelle" else int(which), form, cache)
        matched = {title_key(x["title"]) for x in update.by_words(section, update.fetch(section, cache)[2])}
        # Un épisode retiré à la main (« Ranger dans », exclu, décoché) ne revient pas par un mot-clé
        matched -= update.title_keys(section, update.MOVED, update.EXCLUDED)
        return page_section(uid, which, form, picks | {episode_id(k) for k in matched})

    def same_origin(self) -> bool:
        """Refuse un formulaire envoyé depuis un autre site (la session Authelia suivrait)."""
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site == "same-origin"
        origin = self.headers.get("Origin")
        return bool(origin) and urlsplit(origin).netloc == self.headers.get("Host")

    def post(self):
        size = int(self.headers.get("Content-Length") or 0)
        kind = self.headers.get("Content-Type", "")
        upload = kind.startswith("multipart/form-data") and self.path.startswith("/titres/")
        if size > (MAX_UPLOAD if upload else 100_000):
            self.close_connection = True   # le reste de l'envoi n'est pas lu
            raise Refused("Cette image est trop lourde : 1 Mo au plus." if upload else "Formulaire trop long.")
        body, file = self.rfile.read(size), b""
        if upload:
            fields = {}
            for part in message_from_bytes(f"Content-Type: {kind}\r\n\r\n".encode() + body).walk():
                name = part.get_param("name", header="Content-Disposition")
                if name == "file":
                    file = part.get_payload(decode=True) or b""
                elif name:
                    fields.setdefault(name, []).append((part.get_payload(decode=True) or b"").decode())
        else:
            fields = parse_qs(body.decode(), max_num_fields=5000)
        form = {k: v[0] for k, v in fields.items()}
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
        parts = [p for p in path.split("/") if p]
        if len(parts) == 4 and parts[0] in ("couper", "annuler", "sans-pub", "generique"):
            found = find_episode(*parts[1:])
            if not found:
                raise Refused("Cet épisode n'existe plus.")
            try:
                start = float(form.get("start", "0" if parts[0] != "generique" else "").replace(",", "."))
            except ValueError:
                raise Refused("Le début doit être un nombre de secondes.")
            if parts[0] == "generique":
                add_intro(parts[1], int(parts[2]), found[1], start, bool(form.get("everywhere")))
                return self.redirect(f"/pack/{parts[1]}#pub")
            edit_episode(found[1], {"couper": "cut", "annuler": "undo", "sans-pub": "none"}[parts[0]], start)
            return self.redirect("/episode/" + "/".join(parts[1:]))
        if len(parts) == 4 and parts[0] in ("ranger", "laisser", "exclure"):
            found = find_episode(*parts[1:])
            if not found:
                raise Refused("Cet épisode n'existe plus.")
            target = sort_episode(parts[1], int(parts[2]), {"ranger": "move", "laisser": "keep", "exclure": "exclude"}[parts[0]],
                                  found[1], form.get("to", ""))
            if parts[0] == "exclure":
                return self.redirect(f"/pack/{parts[1]}")
            return self.redirect(f"/episode/{parts[1]}/{target}/{parts[3]}")
        if len(parts) == 3 and parts[0] == "section":
            form.setdefault("after", "")   # parse_qs ignore les champs vides : « En premier »
            uid, which = parts[1:]
            by_hand = set(fields.get("hand", []))
            if form.get("do") != "save":
                page = self.preview_section(uid, which, form, by_hand)
            else:
                picks = by_hand | set(fields.get("pick", []))
                try:
                    save_section(uid, None if which == "nouvelle" else int(which) if which.isdigit() else -1, form, picks)
                    return self.redirect(f"/sections/{uid}")
                except Refused as err:
                    page = page_section(uid, which, form, picks, str(err))
            if page:
                return self.reply(page)
        if len(parts) == 3 and parts[0] == "section-supprimer" and parts[2].isdigit():
            change_sections(parts[1], form.get("state", ""), lambda entry, cache: without_section(entry, int(parts[2]), cache))
            return self.redirect(f"/sections/{parts[1]}")
        if path == "/carte-faite":
            card_done(form, fields.get("pack", []))
            return self.reply(b"ok", ctype="text/plain")
        if path == "/remettre-episode":
            if not form.get("section", "").isdigit():
                raise Refused("Cette section n'existe pas.")
            sort_episode(form.get("uuid", ""), int(form["section"]), "restore", title=form.get("title", ""))
            return self.redirect(f"/pack/{form['uuid']}")
        if path == "/generique-retirer":
            remove_intro(form.get("uuid", ""), form.get("ref", ""))
            return self.redirect(f"/pack/{form['uuid']}#pub")
        if len(parts) == 2 and parts[0] == "titres":
            save_titles(parts[1], cut_words(form), form.get("cover", ""), file)
            return self.redirect(f"/pack/{parts[1]}")
        if path == "/retirer":
            move_entry(form.get("uuid", ""), restore=False)
            return self.redirect("/")
        if path == "/remettre":
            entry = move_entry(form.get("uuid", ""), restore=True)
            return self.redirect(f"/pack/{entry['uuid']}")
        if path == "/ajouter":
            source, _, _, eps = read_source(form)
            include, exclude = words(form.get("include", "")), words(form.get("exclude", ""))
            try:
                if not filter_episodes(eps, include, exclude):
                    raise Refused("Aucun épisode ne passe ces filtres.")
                entry = add_entry(source, form.get("title", ""), include, exclude, form.get("cover", ""), cut_words(form))
            except Refused as err:
                return self.reply(page_preview(form, str(err)), 400)
            if form.get("go") == "sections":
                return self.redirect(f"/section/{entry['uuid']}/nouvelle")
            if not lock_text():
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
        # update.py retire son verrou en s'arrêtant ; sinon il bloquerait dix minutes de plus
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
