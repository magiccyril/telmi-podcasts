#!/usr/bin/env python3
"""
Met à jour tous les packs déclarés dans podcasts.json : télécharge les nouveaux épisodes et
régénère uniquement les packs qui ont changé, sans poser de question.

Usage : python3 update.py                  # tous les packs
        python3 update.py poupouche        # seulement les packs dont le titre contient « poupouche »
        python3 update.py --dry-run        # montre ce que donnent les filtres, sans rien télécharger
        python3 update.py --force bestioles  # régénère le pack même sans nouvel épisode
        python3 update.py --add [URL]      # ajoute un podcast (recherche Radio France, ou URL / flux RSS)
        python3 update.py --intro 32 nicolas  # le générique commence à 32 s : coupe ce qui précède
        python3 update.py --install /Volumes/SD  # copie les packs nouveaux ou modifiés sur la carte SD

Format d'une entrée de podcasts.json :
  title       titre du pack (lu en TTS), donne aussi le nom du dossier et du ZIP
  radiofrance id de l'émission Radio France   ┐ l'un ou l'autre
  rss         URL d'un flux RSS               ┘
  include     (optionnel) mots dont au moins un doit figurer dans le titre de l'épisode
  exclude     (optionnel) mots qui excluent l'épisode
              (insensible à la casse et aux accents)
  question    (optionnel) question du menu, sinon « Quelle histoire veux-tu écouter ? »
  folder      (optionnel) dossier des MP3, sinon dérivé du titre
  sections    (à la place de la source) liste de sous-packs, chacun avec title, la source et
              optionnellement include / exclude / folder : on choisit la section, puis l'épisode
  intro       (optionnel, sur un pack ou une section) extrait du générique, ou liste d'extraits,
              posé par --intro ou le backoffice : tout ce qui le précède (les pubs) est coupé
  others      (sur une section) prend tout ce qu'aucune autre section de sa source ne retient ;
              avec "quiet", sans signaler ses nouveaux épisodes comme « à ranger »
  manual      (sur une section) aucun mot-clé : seulement les épisodes choisis à la main
  added_titles, moved_titles, excluded_titles   (posés par le backoffice) choix par épisode,
              qui passent avant include / exclude
  title_cut   textes à retirer des titres d'épisodes, à l'écran et à la voix
  cover       "podcast" : pochette officielle, pour un pack simple qui écarte des épisodes
  look        présentation du pack à sa dernière génération (generate_pack.LOOK)
  rebuild     (posé par le backoffice) refaire le pack même sans nouvel épisode
  uuid        identifiant fixe du pack : Telmi le reconnaît d'une génération à l'autre
  version     dernière version générée (0 = jamais générée), incrémentée à chaque génération
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image

from download_podcast import (
    assign_stems, dedupe_episodes, download_file, episode_order, filter_episodes, find_existing, get_show_id, normalize, pick_show_interactively,
    radiofrance_episodes, rss_episodes, safe_folder_name, sync_folder, title_key,
)
from generate_pack import DEFAULT_QUESTION, build_grouped_pack, build_pack, pack_slug, LOOK
from intro import ad_missed, cut_manually, save_reference, trim_by_witnesses, trim_folder
from lengths import Budget, repair

ROOT = Path(__file__).parent
# MP3 et packs : dataset TrueNAS tank/media/stories, vu par le partage SMB « Media » sur le Mac,
# par NFS dans le conteneur de Harbour (TELMI_DATA=/data).
DEFAULT_DATA = Path(os.environ.get("TELMI_DATA", "/Volumes/Media/stories/telmi"))
# podcasts.json et intros/ vivent dans le dossier de données, plus dans le dépôt : le Mac et
# Harbour partagent ainsi la même configuration (fixé par use_data()).
CONFIG_DIR = DEFAULT_DATA
CONFIG = CONFIG_DIR / "podcasts.json"
INTROS = "intros"  # extraits de générique, à côté de podcasts.json
LOCK_NAME = ".update.lock"
LOCK_BEAT = 30      # secondes entre deux signes de vie
LOCK_STALE = 600    # sans signe de vie depuis ce temps, le verrou est abandonné


def use_data(data: Path) -> None:
    """Prend podcasts.json et intros/ dans `data`. Au premier lancement, les y copie depuis le
    dépôt (ancien emplacement), sans jamais écraser un fichier déjà présent."""
    global CONFIG_DIR, CONFIG
    CONFIG_DIR, CONFIG = data, data / "podcasts.json"
    if CONFIG.is_file():
        return
    legacy = ROOT / "podcasts.json"
    if not legacy.is_file():
        raise SystemExit(f"Configuration introuvable : {CONFIG}")
    shutil.copyfile(legacy, CONFIG)
    copied = 0
    for wav in sorted((ROOT / INTROS).glob("*.wav")):
        dest = data / INTROS / wav.name
        if not dest.exists():
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(wav, dest)
            copied += 1
    print(f"Configuration copiée du dépôt vers {data} : podcasts.json et {copied} générique(s).\n"
          f"C'est désormais celle-ci qui fait foi.")


def lock_text(data: Path) -> str:
    """Qui tient le verrou, ou "" s'il est libre ou abandonné."""
    path = data / LOCK_NAME
    try:
        if time.time() - path.stat().st_mtime > LOCK_STALE:
            return ""
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


class UpdateLock:
    """Empêche deux update.py de tourner en même temps sur le même dossier (le Mac et Harbour).
    Un simple fichier créé en exclusif : flock n'est pas fiable à travers SMB et NFS. Celui qui le
    tient le rafraîchit toutes les LOCK_BEAT secondes : un verrou qui n'a pas bougé depuis
    LOCK_STALE secondes est abandonné (programme tué, machine éteinte). `on_lost` est appelé si un
    autre l'a repris entre-temps (Mac sorti de veille)."""

    def __init__(self, data: Path, on_lost=None):
        self.path = data / LOCK_NAME
        self.on_lost = on_lost
        self.text = ""
        self.done = threading.Event()

    def __enter__(self):
        try:
            if time.time() - self.path.stat().st_mtime > LOCK_STALE:
                print(f"Verrou abandonné supprimé : {self.path.read_text().strip()}")
                self.path.unlink()
        except FileNotFoundError:
            pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o664)
        except FileExistsError:
            raise SystemExit(f"Une mise à jour tourne déjà : {lock_text(self.path.parent)}\n"
                             f"Si elle a été tuée, son verrou sera ignoré dans {LOCK_STALE // 60} minutes.")
        self.text = f"{socket.gethostname()} pid {os.getpid()} depuis {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        with os.fdopen(fd, "w") as f:
            f.write(self.text)
        threading.Thread(target=self.beat, daemon=True).start()
        return self

    def beat(self) -> None:
        while not self.done.wait(LOCK_BEAT):
            try:
                if self.path.read_text() != self.text:
                    if self.on_lost:
                        self.on_lost()
                    return
                os.utime(self.path)
            except OSError:
                pass   # NAS injoignable un instant : on réessaie au battement suivant

    def __exit__(self, *exc):
        self.done.set()
        try:
            if self.path.read_text() == self.text:
                self.path.unlink()
        except FileNotFoundError:
            pass


def load_config() -> list:
    entries = json.loads(CONFIG.read_text())
    changed = False
    for entry in entries:
        if not entry.get("uuid"):
            entry["uuid"] = str(uuid.uuid4())
            changed = True
        entry.setdefault("version", 0)
    if changed:
        save_config(entries)
    return entries


def save_config(entries: list) -> None:
    # Remplacement atomique : le backoffice (web.py) lit ce fichier à tout moment
    tmp = CONFIG.with_name(f".{CONFIG.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, CONFIG)


def fetch(entry: dict, cache: dict):
    """Récupère les épisodes de la source, une seule fois par source (plusieurs packs peuvent
    filtrer le même podcast)."""
    key = source_key(entry)
    if key not in cache:
        if key[0] == "rss":
            cache[key] = rss_episodes(entry["rss"])
        else:
            cache[key] = radiofrance_episodes(entry["radiofrance"], entry["title"])
    return cache[key]


COVERS = ".couvertures"   # images officielles des podcasts découpés en sections


def chosen_cover(entry: dict, data: Path) -> Optional[Path]:
    """L'image choisie au backoffice : `cover` est alors le nom d'un fichier de .couvertures/."""
    name = entry.get("cover")
    if not name or name == "podcast":
        return None
    path = data / COVERS / Path(name).name
    if path.is_file():
        return path
    print(f"  Pochette choisie introuvable : {path}")
    return None


def show_cover(entry: dict, cache: dict, data: Path) -> Optional[Path]:
    """L'image officielle du podcast, pour un pack dont toutes les sections en viennent, ou un pack
    simple qui la demande (`"cover": "podcast"`). Sinon le pack prendrait celle de sa première
    section, donc d'un épisode ou d'une saison. Téléchargée une seule fois : supprimer le fichier
    pour la rafraîchir. Une image choisie au backoffice passe avant tout."""
    if chosen := chosen_cover(entry, data):
        return chosen
    sections = entry.get("sections")
    if sections is None:
        if entry.get("cover") != "podcast":
            return None
        sections = [entry]
    elif len(sections) < 2 or len({source_key(s) for s in sections}) != 1:
        return None
    path = data / COVERS / f"{entry['uuid']}.img"
    if not path.is_file():
        _, url, _ = fetch(sections[0], cache)
        if not url:
            return None
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        try:
            download_file(url, tmp)
            with Image.open(tmp) as img:
                img.load()
            os.replace(tmp, path)
        except Exception as e:
            print(f"  Couverture du podcast non disponible : {e}")
            tmp.unlink(missing_ok=True)
            return None
    return path


def source_dir(source: dict, data: Path) -> Path:
    return data / source.get("folder", safe_folder_name(source["title"]))


def source_key(source: dict) -> tuple:
    return ("rss", source["rss"]) if "rss" in source else ("radiofrance", source["radiofrance"])


def intro_refs(source: dict) -> list:
    """Les génériques d'une source : `intro` est un chemin, ou une liste si l'émission en a changé."""
    value = source.get("intro") or []
    return [value] if isinstance(value, str) else list(value)


def add_intro_ref(source: dict, ref: str) -> None:
    refs = intro_refs(source)
    if ref not in refs:
        refs.append(ref)
    source["intro"] = refs[0] if len(refs) == 1 else refs


def new_ref_name(title: str) -> str:
    """Un nouveau fichier à chaque fois : les épisodes déjà reconnus gardent l'empreinte de l'ancien."""
    return f"{INTROS}/{safe_folder_name(title)} {datetime.now():%Y-%m-%d %H%M%S}.wav"


def taken_by_siblings(section: dict, sections: list, cache: dict) -> set:
    """Pour une section `"others": true` : les titres déjà retenus par les autres sections de la
    même source. La section « reste » prend tout le reste, y compris les nouveaux épisodes qu'aucun
    filtre ne prévoit encore. Un épisode exclu d'un thème reste « retenu » : il ne revient pas ici."""
    taken = set()
    for sib in sections:
        if sib is section or sib.get("others") or source_key(sib) != source_key(section):
            continue
        _, _, episodes = fetch(sib, cache)
        added, moved = title_keys(sib, ADDED), title_keys(sib, MOVED)
        taken |= {ep["title"] for ep in by_words(sib, episodes) if not moved or title_key(ep["title"]) not in moved}
        if added:
            taken |= {ep["title"] for ep in episodes if title_key(ep["title"]) in added}
    return taken


def by_words(source: dict, episodes: list) -> list:
    """Ce que retiennent les mots-clés. Rien pour une section `"manual": true`, composée à la main."""
    return [] if source.get("manual") else filter_episodes(episodes, source.get("include"), source.get("exclude"))


# Choix faits épisode par épisode au backoffice, dans la section concernée. Ils passent avant les
# mots-clés. Des titres complets, comparés par title_key.
ADDED = "added_titles"         # rangé ici (ou laissé ici, pour la section « reste »)
MOVED = "moved_titles"         # rangé dans une autre section
EXCLUDED = "excluded_titles"   # exclu du pack


def title_keys(source: dict, *fields: str) -> set:
    return {title_key(t) for f in fields for t in source.get(f, [])}


def select_episodes(source: dict, episodes: list, skip: Optional[set] = None) -> list:
    """Les épisodes d'une source : ses filtres, moins `skip`, puis les choix faits à la main."""
    kept = {id(ep) for ep in by_words(source, episodes) if ep["title"] not in (skip or ())}
    added, dropped = title_keys(source, ADDED), title_keys(source, MOVED, EXCLUDED)
    if not added and not dropped:
        return [ep for ep in episodes if id(ep) in kept]
    out = []
    for ep in episodes:
        key = title_key(ep["title"])
        if key not in dropped and (id(ep) in kept or key in added):
            out.append(ep)
    return out


def retouched(folders: list, zip_path: Path) -> list:
    """Les MP3 modifiés après la génération du pack."""
    built = zip_path.stat().st_mtime
    return [f for d in folders for f in d.glob("*.mp3") if f.stat().st_mtime > built]


class Witnesses:
    """Témoins pour la mesure des pubs (`"ads": "witness"`) : d'autres épisodes du même flux,
    téléchargés au même moment que les nouveaux, donc avec la même pub. Une seule fois par flux et
    par exécution, et seulement s'il y a un épisode à traiter. Pris parmi les épisodes que le pack
    ne retient pas, pour ne jamais comparer un épisode à lui-même ni à sa propre série.
    `"witness_rss"` sur le pack les prend dans un autre flux qui diffuse la même pub, quand celui du
    pack n'en a pas de bons (épisodes écartés au même générique, ou sans pub)."""
    COUNT = 2

    def __init__(self):
        self.dir: Optional[Path] = None
        self.by_feed: dict = {}

    def get(self, source: dict, cache: dict, avoid: set) -> list:
        # Avec les titres à éviter : deux packs peuvent prendre leurs témoins dans le même flux
        key = (source_key(source), frozenset(avoid))
        if key not in self.by_feed:
            _, _, episodes = fetch(source, cache)
            if self.dir is None:
                self.dir = Path(tempfile.mkdtemp(prefix="telmi-temoins-"))
            found = []
            for ep in episodes:  # du plus récent au plus ancien
                if ep["title"] in avoid:
                    continue
                url = ep["audio"]() if callable(ep["audio"]) else ep["audio"]
                if not url:
                    continue
                dest = self.dir / f"{len(self.by_feed)}_{len(found)}.audio"
                download_file(url, dest)
                found.append(dest)
                if len(found) == self.COUNT:
                    break
            print(f"     (témoins pour la mesure des pubs : {len(found)} épisode(s) téléchargé(s))")
            self.by_feed[key] = found
        return self.by_feed[key]

    def cleanup(self) -> None:
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


def sync_source(source: dict, args, cache: dict, indent: str = "  ", skip: Optional[set] = None,
                order: Optional[str] = None, ads: Optional[str] = None, ad_ctx: Optional[dict] = None,
                long_ctx: Optional[dict] = None):
    """Télécharge les épisodes d'une source (un pack simple ou une section) dans son dossier et
    coupe les pubs si un générique est connu. `skip` : titres à ignorer (section « reste »).
    Renvoie (dossier, nombre de fichiers ajoutés ou modifiés), ou None si la source n'a rien donné."""
    _, cover, episodes = fetch(source, cache)
    episodes = select_episodes(source, episodes, skip)
    if source.get("order", order) == "episode":
        episodes = episode_order(episodes)
    if not episodes:
        print(f"{indent}Aucun épisode ne correspond au filtre.")
        return None
    if source.get("include") or source.get("exclude") or source.get("manual"):
        # Couverture = celle de l'épisode retenu le plus récent, plus parlante que celle du
        # podcast entier quand on n'en garde qu'une série.
        cover = episodes[0]["image_url"] or cover

    out_dir = source_dir(source, args.data)

    if args.dry_run:
        episodes = dedupe_episodes(assign_stems(episodes))
        missing = [ep for ep in episodes
                   if not out_dir.is_dir() or not find_existing(out_dir, ep["title"], ep["stem"])]
        print(f"{indent}{len(episodes)} épisode(s) retenu(s), {len(missing)} à télécharger")
        for ep in missing[:10]:
            print(f"{indent}  + {ep['title']}")
        if len(missing) > 10:
            print(f"{indent}  … et {len(missing) - 10} autre(s)")
        if source.get("ads", ads) == "witness":
            print(f"{indent}  (pub mesurée par témoins après téléchargement)")
        return out_dir, len(missing)

    changed = sync_folder(episodes, out_dir, cover)
    cut, unresolved = None, []   # cut(dossier) : coupe la pub du début, refaite sur un épisode retéléchargé
    if source.get("intro"):
        refs = [CONFIG_DIR / r for r in intro_refs(source)]
        for ref in refs:
            if not ref.is_file():
                print(f"{indent}Erreur : générique absent, ignoré : {ref.name}")
        refs = [ref for ref in refs if ref.is_file()]
        if refs:
            changed += trim_folder(out_dir, refs, indent)
            cut = lambda folder: trim_folder(folder, refs, indent)
    elif source.get("ads", ads) == "witness" and ad_ctx is not None:
        cut = lambda folder: trim_by_witnesses(
            folder, lambda: ad_ctx["witnesses"].get(ad_ctx["feed"] or source, cache, ad_ctx["avoid"]), indent)
        trimmed, unresolved = cut(out_dir)
        changed += trimmed
    if long_ctx is not None:
        fixed, stuck = repair(dedupe_episodes(assign_stems(episodes)), out_dir, cut, long_ctx["budget"], indent)
        changed += fixed
        if stuck:
            long_ctx["alerts"].append((long_ctx["pack"], source["title"], stuck))
        unresolved = [name for name in unresolved if ad_missed(out_dir / name)]   # réglés entre-temps
    if unresolved:
        ad_ctx["alerts"].append((ad_ctx["pack"], source["title"], out_dir, unresolved))
    return out_dir, changed


# --- --add ---

def add_podcast(url: str, entries: list) -> dict:
    """Ajoute une entrée à podcasts.json, depuis la recherche Radio France (sans URL), une URL
    radiofrance.fr ou l'URL d'un flux RSS."""
    if not url:
        show_id, show_title = pick_show_interactively()
        source = {"radiofrance": show_id}
    elif "radiofrance.fr" in url:
        show_id, show_title = get_show_id(url.rstrip("/").split("/")[-1])
        source = {"radiofrance": show_id}
    else:
        show_title, _, episodes = rss_episodes(url)
        print(f"Flux RSS : {show_title} ({len(episodes)} épisodes)")
        source = {"rss": url}

    def sources(e):
        return [e] + e.get("sections", [])
    for e in entries:
        if any(src.get(k) == v for src in sources(e) for k, v in source.items()):
            print(f"⚠ Cette source alimente déjà « {e['title']} ». Pour un deuxième pack, "
                  f"pense à filtrer les épisodes avec include / exclude.")

    title = input(f"Titre du pack [{show_title}] : ").strip() or show_title
    entry = {"title": title, **source, "uuid": str(uuid.uuid4()), "version": 0}
    entries.append(entry)
    save_config(entries)
    print(f"Ajouté à podcasts.json : « {title} »")
    return entry


# --- --intro ---

def find_source(entries: list, names: list):
    """La source (pack simple ou section) désignée par `names`, et le pack qui la contient."""
    wanted = [normalize(n) for n in names]
    hits = []
    for entry in entries:
        for src in entry.get("sections") or [entry]:
            if all(w in normalize(src["title"]) for w in wanted):
                hits.append((entry, src))
    if len(hits) != 1:
        found = ", ".join(f"« {src['title']} »" for _, src in hits) or "aucun"
        raise SystemExit(f"--intro doit désigner un seul pack ou une seule section (trouvé : {found}).")
    return hits[0]


def set_intro(entries: list, names: list, seconds: float, ref_mp3: Optional[Path], data: Path) -> dict:
    """Enregistre le générique de la source désignée et le déclare dans podcasts.json.
    Renvoie le pack à régénérer."""
    entry, src = find_source(entries, names)
    if ref_mp3 is None:
        mp3s = sorted(source_dir(src, data).glob("*.mp3"))
        if not mp3s:
            raise SystemExit(f"Aucun MP3 dans {source_dir(src, data)} : lance d'abord update.py.")
        ref_mp3 = mp3s[0]
    ref = new_ref_name(src["title"])
    save_reference(ref_mp3, seconds, CONFIG_DIR / ref)
    add_intro_ref(src, ref)
    save_config(entries)
    print(f"Générique de « {src['title']} » pris dans {ref_mp3.name} à {seconds:g} s → {ref}")
    return entry


# --- --install ---

def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if not "̀" <= c <= "ͯ")


def telmi_dir_name(md: dict) -> str:
    """Nom du dossier d'une histoire sur la carte, calculé comme Telmi Sync
    (generateDirNameStory) : <catégorie>_<âge>_<titre>_<uuid>."""
    def norm(text: str) -> str:
        return re.sub(r"[^a-zA-Z0-9\-.]+", " ", _strip_accents(text))
    age = md.get("age")
    age_str = "" if age is None else f"{int(age):02d}"[:2]
    uid = re.sub(r"[^a-z0-9]+", "-", _strip_accents(md["uuid"]).lower())
    return f"{norm(md.get('category') or '')[:32]}_{age_str}_{norm(md['title'])[:32]}_{uid[:36]}"


def rmtree_sd(path: Path) -> None:
    """shutil.rmtree, en ignorant les fichiers déjà disparus. Sur une carte FAT, macOS accompagne
    chaque fichier d'un `._<nom>` (attributs étendus) et le supprime avec lui. rmtree, qui l'a
    listé juste avant, échouait alors en voulant l'effacer à son tour (FileNotFoundError)."""
    def ignore_missing(func, p, exc_info):
        if not issubclass(exc_info[0], FileNotFoundError):
            raise exc_info[1]
    shutil.rmtree(path, onerror=ignore_missing)


def installed_stories(stories: Path) -> dict:
    """uuid → [(dossier, version)] des histoires présentes sur la carte."""
    found: dict = {}
    for d in stories.iterdir():
        md_path = d / "metadata.json"
        if d.name.startswith(".") or not md_path.is_file():
            continue
        try:
            md = json.loads(md_path.read_text())
            found.setdefault(md["uuid"], []).append((d, int(md.get("version") or 0)))
        except (ValueError, KeyError):
            continue
    return found


def install_packs(entries: list, data: Path, sd: Path) -> None:
    """Copie sur la carte les packs absents ou plus récents que la version installée, en
    remplaçant l'ancienne version (même UUID, même si le titre a changé)."""
    stories = sd / "Stories"
    stories.mkdir(exist_ok=True)
    installed = installed_stories(stories)
    print(f"\nInstallation sur {sd} :")
    copied = 0
    for entry in entries:
        pack_dir = data / f"{pack_slug(entry['title'])}_pack"
        if not (pack_dir / "metadata.json").is_file():
            continue
        md = json.loads((pack_dir / "metadata.json").read_text())
        current = installed.get(md["uuid"], [])
        if any(v >= int(md["version"]) for _, v in current):
            continue
        tmp = stories / f".telmi_tmp_{md['uuid']}"
        if tmp.exists():
            rmtree_sd(tmp)
        # copyfile plutôt que copy2 : pas d'attributs étendus, donc pas de fichiers ._ sur la carte
        shutil.copytree(pack_dir, tmp, copy_function=shutil.copyfile)
        for old, _ in current:
            rmtree_sd(old)
        tmp.rename(stories / telmi_dir_name(md))
        print(f"  {'mis à jour' if current else 'ajouté'} : {entry['title']} (version {md['version']})")
        copied += 1
    if not copied:
        print("  La carte est déjà à jour.")


# --- Main ---

def main() -> None:
    # Affichage ligne par ligne, même quand la sortie passe par un pipe (`| tee update.log`)
    sys.stdout.reconfigure(line_buffering=True)
    # Fichiers modifiables par le groupe : le Mac (SMB, compte cyril) et Harbour (NFS, compte
    # media) écrivent dans le même dossier, dont le groupe commun est media
    os.umask(0o002)
    # Arrêt du conteneur : sortir proprement, pour retirer le verrou et l'épisode à moitié écrit
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Mise à jour interrompue."))
    parser = argparse.ArgumentParser(description="Met à jour les packs Telmi déclarés dans podcasts.json")
    parser.add_argument("names", nargs="*", help="ne traiter que les packs dont le titre contient ces mots")
    parser.add_argument("--dry-run", action="store_true", help="afficher les épisodes retenus sans rien télécharger")
    parser.add_argument("--force", action="store_true", help="régénérer le pack même sans nouvel épisode")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA,
                        help=f"dossier qui contient les MP3 et les packs (défaut : $TELMI_DATA, sinon {DEFAULT_DATA})")
    parser.add_argument("--add", nargs="?", const="", metavar="URL",
                        help="ajouter un podcast : recherche Radio France, ou URL radiofrance.fr / flux RSS")
    parser.add_argument("--intro", type=float, metavar="SECONDE",
                        help="le générique commence à cette seconde (dans le 1er MP3 du pack, ou --from) : "
                             "les pubs qui le précèdent sont coupées dans tous les épisodes")
    parser.add_argument("--from", dest="intro_from", type=Path, metavar="MP3",
                        help="avec --intro : épisode où le générique a été repéré")
    parser.add_argument("--cut", nargs=2, metavar=("SECONDE", "MP3"),
                        help="couper à la main tout ce qui précède SECONDE dans MP3 (pub non mesurée), "
                             "le pack est régénéré à la mise à jour suivante")
    parser.add_argument("--install", type=Path, metavar="CARTE_SD",
                        help="copier sur la carte SD de la Miyoo les packs absents ou plus récents")
    args = parser.parse_args()

    if args.cut:
        mp3 = Path(args.cut[1])
        if not mp3.is_file():
            raise SystemExit(f"Fichier introuvable : {mp3}")
        cut_manually(mp3, float(args.cut[0]))
        print(f"Coupé avant {float(args.cut[0]):g} s : {mp3.name}\n"
              f"Le pack sera régénéré à la prochaine mise à jour (python3 update.py)")
        return

    # Ne jamais créer le dossier : partage SMB non monté = /Volumes/Media absent, et on écrirait
    # les MP3 sur le disque local du Mac sans s'en rendre compte.
    if not args.data.is_dir():
        raise SystemExit(f"Dossier de données introuvable : {args.data}\n"
                         "Monte le partage (Finder → ⌘K → smb://192.168.81.12/Media) ou passe --data.")

    if args.install and not args.install.is_dir():
        raise SystemExit(f"Carte SD introuvable : {args.install}")

    use_data(args.data)
    if args.dry_run:  # ne modifie rien, pas besoin de verrou
        run(args)
        return
    # Verrou repris par un autre : s'arrêter comme sur un SIGTERM plutôt que d'écrire à deux
    with UpdateLock(args.data, on_lost=lambda: os.kill(os.getpid(), signal.SIGTERM)):
        run(args)


def run(args) -> None:
    entries = load_config()
    if args.add is not None:
        entry = add_podcast(args.add, entries)
        if input("Télécharger et générer le pack maintenant ? [O/n] ").strip().lower() in ("n", "non"):
            print(f"Plus tard : python3 update.py --dry-run \"{entry['title']}\" pour vérifier, "
                  f"puis sans --dry-run pour télécharger.")
            return
        entries_todo = [entry]
    elif args.intro is not None:
        if not args.names:
            raise SystemExit("--intro : indique le pack ou la section, ex. update.py --intro 32 nicolas")
        entries_todo = [set_intro(entries, args.names, args.intro, args.intro_from, args.data)]
    elif args.names:
        wanted = [normalize(n) for n in args.names]

        def matches(entry: dict) -> bool:
            # Le titre du pack ou celui d'une de ses sections
            titles = [entry["title"]] + [sec["title"] for sec in entry.get("sections", [])]
            return any(w in normalize(t) for w in wanted for t in titles)

        entries_todo = [e for e in entries if matches(e)]
    else:
        entries_todo = entries
    if not entries_todo:
        raise SystemExit("Aucun pack ne correspond.")

    cache: dict = {}
    built, failed = [], []
    to_sort = []  # (pack, section « reste », nombre d'épisodes à ranger)
    witnesses = Witnesses()
    budget = Budget()
    long_alerts: list = []  # (pack, section, fichiers restés trop longs malgré les retéléchargements)
    ad_alerts: list = []  # (pack, section, dossier, fichiers dont la pub n'a pas été mesurée)

    for entry in entries_todo:
        title = entry["title"]
        print(f"\n=== {title}")
        sections = entry.get("sections")
        ad_ctx = None
        if any(src.get("ads", entry.get("ads")) == "witness" for src in sections or [entry]):
            avoid = set()  # titres retenus par le pack : jamais pris comme témoins
            for src in sections or [entry]:
                _, _, eps = fetch(src, cache)
                avoid |= {ep["title"] for ep in by_words(src, eps)}
                avoid |= {ep["title"] for ep in select_episodes(src, eps)}
            feed = {"rss": entry["witness_rss"]} if entry.get("witness_rss") else None
            ad_ctx = {"witnesses": witnesses, "feed": feed, "avoid": avoid, "alerts": ad_alerts, "pack": title}
        long_ctx = {"budget": budget, "alerts": long_alerts, "pack": title}
        try:
            if sections:
                synced = []
                for section in sections:
                    print(f"  -- {section['title']}")
                    skip = taken_by_siblings(section, sections, cache) if section.get("others") else None
                    # Alerte seulement pour ce qui arrive après le premier téléchargement
                    known = source_dir(section, args.data).is_dir()
                    result = sync_source(section, args, cache, indent="     ", skip=skip,
                                         order=entry.get("order"), ads=entry.get("ads"), ad_ctx=ad_ctx,
                                         long_ctx=long_ctx)
                    if result:
                        synced.append((section["title"], *result))
                        if section.get("others") and not section.get("quiet") and known and result[1]:
                            _, _, eps = fetch(section, cache)
                            placed = title_keys(section, ADDED)
                            n = sum(title_key(ep["title"]) not in placed for ep in select_episodes(section, eps, skip))
                            if n:
                                to_sort.append((title, section["title"], n))
            else:
                result = sync_source(entry, args, cache, ad_ctx=ad_ctx, long_ctx=long_ctx)
                synced = [(title, *result)] if result else []
        except Exception as e:
            print(f"  Erreur de lecture de la source : {e}")
            failed.append(title)
            continue
        if args.dry_run or not synced:
            continue

        changed = sum(n for _, _, n in synced)
        zip_path = args.data / f"{pack_slug(title)}.zip"
        # MP3 retouchés depuis la dernière génération (pub coupée à la main, ici ou au backoffice)
        if zip_path.exists():
            changed = changed or len(retouched([d for _, d, _ in synced], zip_path))
        # Épisode rangé, exclu ou remis au backoffice : rien ne le montre dans les dossiers
        changed = changed or int(bool(entry.get("rebuild")))
        restyled = entry.get("look", 1) != LOOK
        if not changed and not restyled and zip_path.exists() and entry["version"] and not args.force:
            print(f"  À jour.")
            continue

        if restyled and not changed:
            print("  Nouvelle présentation, génération du pack…")
        else:
            print(f"  {changed} épisode(s) nouveau(x) ou modifié(s), génération du pack…")
        version = entry["version"] + 1
        question = entry.get("question", DEFAULT_QUESTION)
        try:
            if sections:
                build_grouped_pack([(t, d.resolve()) for t, d, _ in synced], args.data.resolve(),
                                   title, question, pack_uuid=entry["uuid"], version=version,
                                   latest=entry.get("latest", 0), cover=show_cover(entry, cache, args.data),
                                   title_cut=entry.get("title_cut"))
            else:
                build_pack(synced[0][1].resolve(), title, question,
                           pack_uuid=entry["uuid"], version=version,
                           cover=show_cover(entry, cache, args.data), title_cut=entry.get("title_cut"))
        except Exception as e:
            print(f"  Erreur de génération : {e}")
            failed.append(title)
            continue
        entry["version"], entry["look"] = version, LOOK
        save_config(load_config_merge(entry))
        built.append(zip_path)

    witnesses.cleanup()
    if ad_alerts:
        print("\n" + "=" * 40)
        print("Pub non mesurée, épisode laissé intact : écoute le début et coupe à la main.")
        for pack, section, folder, names in ad_alerts:
            for name in names:
                print(f"  {pack} › {section} : {name}")
                print(f"    python3 update.py --cut <seconde du début de l'histoire> \"{folder / name}\"")
        print("  Puis : python3 update.py \"<pack>\"")
    if long_alerts:
        print("\n" + "=" * 40)
        print("Annonce possible, épisode plus long que prévu : à écouter depuis le backoffice.")
        for pack, section, names in long_alerts:
            for name in names:
                print(f"  {pack} › {section} : {name}")
    if budget.waiting:
        print(f"\n{budget.waiting} épisode(s) trop long(s) à retélécharger à la prochaine mise à jour.")
    if to_sort:
        print("\n" + "=" * 40)
        print("Épisodes non classés (aucun mot-clé ne les prévoit), à ranger dans un thème si besoin :")
        for pack, section, n in to_sort:
            print(f"  {pack} › {section} : {n} épisode(s)")
        print("  → les ranger, ou les laisser là, depuis le backoffice")
    if args.dry_run:
        return
    print("\n" + "=" * 40)
    if built:
        print("Packs régénérés :" if args.install else "Packs à importer dans Telmi Sync :")
        for z in built:
            print(f"  {z}")
    else:
        print("Rien de nouveau.")
    if failed:
        print(f"En échec : {', '.join(failed)}")
    if args.install:
        install_packs(entries_todo, args.data, args.install)


def load_config_merge(updated: dict) -> list:
    """Relit podcasts.json et n'y met à jour que la version de ce pack, pour ne pas écraser une
    modification faite à la main pendant que le script tournait."""
    entries = json.loads(CONFIG.read_text())
    for entry in entries:
        if entry.get("uuid") == updated["uuid"]:
            entry["version"] = updated["version"]
            entry["look"] = updated["look"]
            entry.pop("rebuild", None)
    return entries


if __name__ == "__main__":
    main()
