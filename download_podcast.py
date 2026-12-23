#!/usr/bin/env python3
"""
Télécharge les épisodes d'un podcast (Radio France ou flux RSS) et les convertit en MP3 avec tags ID3.
Usage : python3 download_podcast.py                          # mode recherche interactif (Radio France)
         python3 download_podcast.py <URL_podcast>            # URL Radio France ou URL d'un flux RSS
         python3 download_podcast.py <URL_podcast> <dossier>  # URL + dossier de sortie
"""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional, Union

from mutagen.id3 import ID3

API_BASE = "https://api.radiofrance.fr/v1"
HEADERS = {
    "Accept": "application/x.radiofrance.mobileapi+json",
    "User-Agent": "AppRF",
    "x-token": "9ab343ce-cae2-4bdb-90ca-526a3dede870",
}
STATIONS = {
    "1": "France Inter",
    "2": "France Info",
    "4": "France Musique",
    "5": "France Culture",
    "6": "FIP",
    "7": "Mouv'",
}
ITUNES_NS = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"


# --- API ---

def api_get(path: str) -> dict:
    req = urllib.request.Request(f"{API_BASE}{path}", headers=HEADERS)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def search_shows(query: str) -> list:
    """Retourne la liste des podcasts correspondant à la recherche."""
    data = api_get(f"/stations/search?value={urllib.parse.quote(query)}&include=show")
    results = []
    for item in data.get("data", []):
        ri = item.get("resultItems", {})
        if ri.get("model") == "show":
            station = STATIONS.get(ri.get("stationId", ""), f"Station {ri.get('stationId', '?')}")
            results.append({
                "id": ri["id"],
                "title": re.sub(r"<[^>]+>", "", ri.get("title", "")),
                "station": station,
            })
    return results


def pick_show_interactively():
    """Mode recherche interactif : retourne (show_id, show_title)."""
    while True:
        query = input("\nRecherche : ").strip()
        if not query:
            continue

        results = search_shows(query)
        if not results:
            print("Aucun résultat. Essaie un autre mot-clé.")
            continue

        print()
        for i, r in enumerate(results, 1):
            print(f"  {i}. {r['title']}  ({r['station']})")

        choice = input(f"\nChoix [1] : ").strip() or "1"
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(results):
                selected = results[idx]
                return selected["id"], selected["title"]
        except ValueError:
            pass
        print("Choix invalide.")


def get_show_id(slug: str):
    """Retourne (show_id, show_title) depuis le slug URL."""
    data = api_get(f"/stations/search?value={urllib.parse.quote(slug)}&include=show")
    for item in data.get("data", []):
        ri = item.get("resultItems", {})
        if ri.get("model") == "show":
            return ri["id"], ri.get("title", slug)
    raise SystemExit(f"Podcast introuvable pour le slug : {slug}")


def get_all_episodes(show_id: str) -> list:
    """Récupère tous les épisodes via pagination par date (100 par page)."""
    episodes = []
    seen_ids = set()
    before_ts = None

    while True:
        path = (
            f"/shows/{show_id}/diffusions"
            f"?filter%5Bmanifestations%5D%5Bexists%5D=true&include=show"
        )
        if before_ts is not None:
            path += f"&filter%5BstartTime%5D%5Blt%5D={before_ts}"

        data = api_get(path)
        items = data.get("data", [])
        if not items:
            break

        new_items = [i for i in items if i["diffusions"]["id"] not in seen_ids]
        if not new_items:
            break

        for i in new_items:
            seen_ids.add(i["diffusions"]["id"])
        episodes.extend(new_items)

        oldest_ts = min(i["diffusions"].get("startTime", 0) for i in new_items)
        before_ts = oldest_ts

    return episodes


def get_audio_url(manifestation_ids: list) -> Optional[str]:
    """Retourne l'URL audio de type 'complet' et téléchargeable."""
    candidates = []
    for mid in manifestation_ids:
        try:
            manif = api_get(f"/manifestations/{mid}")["data"]["manifestations"]
            if manif.get("isDownloadable"):
                candidates.append(manif)
        except Exception:
            continue
    # Priorité : complet > autre type
    for m in candidates:
        if m.get("type") == "complet":
            return m["url"]
    return candidates[0]["url"] if candidates else None


def get_image_url(visuals: list, main_image: str) -> Optional[str]:
    """Construit l'URL de l'image de l'épisode."""
    if visuals:
        vmap = {v["name"]: v["visual_uuid"] for v in visuals}
        chosen = vmap.get("square_banner") or vmap.get("square_visual") or visuals[0]["visual_uuid"]
    else:
        chosen = main_image
    if not chosen:
        return None
    return f"{API_BASE}/services/embed/image/{chosen}?preset=568x568"


# --- Téléchargement ---

def download_file(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "AppRF"})
    with urllib.request.urlopen(req) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def download_show_cover(cover_url: Optional[str], out_dir: Path) -> None:
    """Télécharge la couverture du podcast en title.png (utilisée par generate_pack.py)."""
    title_png = out_dir / "title.png"
    if title_png.exists() or not cover_url:
        return
    tmp = out_dir / "_tmp_cover.jpg"
    try:
        download_file(cover_url, tmp)
        subprocess.run(
            ["ffmpeg", "-i", str(tmp), str(title_png), "-y", "-loglevel", "quiet"],
            check=True,
        )
        print(f"  Couverture : title.png")
    except Exception as e:
        print(f"  Couverture non disponible : {e}")
    finally:
        if tmp.exists():
            tmp.unlink()


def convert_to_mp3(src: Path, dest: Path, title: str, date_str: str, cover: Optional[Path]) -> None:
    cmd = ["ffmpeg", "-i", str(src)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-disposition:v", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += [
        "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "44100",
        "-id3v2_version", "3",
        "-metadata", f"title={title}",
        "-metadata", f"date={date_str}",
        str(dest), "-y", "-loglevel", "quiet",
    ]
    subprocess.run(cmd, check=True)


# --- Sources ---
#
# Chaque source renvoie (titre_du_show, url_couverture, épisodes), où chaque épisode est un
# dict {title, timestamp, image_url, audio}. `audio` est une URL, ou une fonction qui la
# renvoie : chez Radio France, la résoudre coûte des appels API, on ne le fait donc que pour
# les épisodes réellement téléchargés.

Episode = dict
AudioRef = Union[str, Callable[[], Optional[str]], None]


def radiofrance_episodes(show_id: str, show_title: str = ""):
    episodes = []
    for item in get_all_episodes(show_id):
        ep = item["diffusions"]
        manif_ids = ep.get("relationships", {}).get("manifestations", [])
        episodes.append({
            "title": ep["title"],
            "timestamp": ep.get("startTime", 0),
            "image_url": get_image_url(ep.get("visuals", []), ep.get("mainImage")),
            "audio": (lambda ids=manif_ids: get_audio_url(ids)),
        })
    episodes.sort(key=lambda e: e["timestamp"], reverse=True)
    cover = episodes[0]["image_url"] if episodes else None
    return show_title, cover, episodes


def seconds(text: Optional[str]) -> float:
    """« 1:02:03 », « 10:12 » ou « 612 » en secondes ; 0 si la durée manque ou est illisible."""
    try:
        return float(sum(float(v) * 60 ** i for i, v in enumerate(reversed((text or "").strip().split(":")))))
    except ValueError:
        return 0.0


def rss_episodes(feed_url: str):
    req = urllib.request.Request(feed_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req) as resp:
        channel = ET.fromstring(resp.read()).find("channel")
    if channel is None:
        raise SystemExit(f"Flux RSS invalide : {feed_url}")

    def image_of(node) -> Optional[str]:
        img = node.find(f"{ITUNES_NS}image")
        if img is not None and img.get("href"):
            return img.get("href")
        return node.findtext("image/url")

    channel_image = image_of(channel)
    episodes = []
    for item in channel.findall("item"):
        enclosure = item.find("enclosure")
        if enclosure is None or not enclosure.get("url"):
            continue
        try:
            timestamp = int(parsedate_to_datetime(item.findtext("pubDate", "")).timestamp())
        except (TypeError, ValueError):
            timestamp = 0
        episodes.append({
            "title": (item.findtext("title") or "").strip(),
            "timestamp": timestamp,
            "image_url": image_of(item) or channel_image,
            "audio": enclosure.get("url"),
            "duration": seconds(item.findtext(f"{ITUNES_NS}duration")),
        })
    episodes.sort(key=lambda e: e["timestamp"], reverse=True)
    return (channel.findtext("title") or "").strip(), channel_image, episodes


# --- Filtre par titre ---

def normalize(text: str) -> str:
    """Minuscules, sans accents ni espaces insécables : « Poupouche » == « poupouche »."""
    text = unicodedata.normalize("NFKD", text.replace("\xa0", " "))
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def filter_episodes(episodes: list, include: Optional[list] = None, exclude: Optional[list] = None) -> list:
    """Garde les épisodes dont le titre contient au moins un mot de `include` (tous si vide)
    et aucun mot de `exclude`."""
    inc = [normalize(w) for w in include or []]
    exc = [normalize(w) for w in exclude or []]

    def keep(ep: Episode) -> bool:
        title = normalize(ep["title"])
        if inc and not any(w in title for w in inc):
            return False
        return not any(w in title for w in exc)

    return [ep for ep in episodes if keep(ep)]


# --- Synchronisation d'un dossier ---

def safe_name(text: str, max_len: int = 60) -> str:
    return re.sub(r"[^\w\s-]", "", text).strip().replace(" ", "_")[:max_len]


def safe_folder_name(text: str) -> str:
    return re.sub(r"[/\\:*?\"<>|]", "", text.replace("\xa0", " ")).strip()


def match_key(name: str, numbered: bool = True) -> str:
    """Clé de comparaison d'un nom de fichier. Normalise en NFC (selon l'outil qui les a créés,
    des noms ont leurs accents décomposés) et confond espaces, espaces insécables et « _ »
    (Radio France retouche parfois la typographie d'un titre). `numbered` : `name` est un nom de
    fichier, dont on retire le préfixe d'ordre `NN_`. Jamais sur un nom tiré d'un titre : un
    titre qui commence par un nombre (« 10. Qui apprivoise qui ») perdrait ce nombre et ne
    correspondrait plus à son fichier `01_10_Qui_apprivoise_qui.mp3`."""
    if numbered:
        name = re.sub(r"^\d+_", "", name)
    return re.sub(r"[\s_]+", "_", unicodedata.normalize("NFC", name))


def title_key(title: str) -> str:
    """Clé d'un titre complet, la même pour le titre du flux et celui du tag ID3."""
    return match_key(safe_name(title, max_len=10**6), numbered=False)


def _long_stem(title: str) -> str:
    """Nom d'un titre en collision après 60 caractères, cf. assign_stems."""
    full = safe_name(title, max_len=10**6)
    return f"{safe_name(title)[:53]}_{hashlib.sha1(full.encode()).hexdigest()[:6]}"


def assign_stems(episodes: list) -> list:
    """Fixe ep["stem"], le nom de fichier (sans préfixe d'ordre) de chaque épisode : safe_name
    du titre, tronqué à 60 caractères. Deux titres longs qui ne diffèrent qu'après le 60e
    caractère (« Nancy Wake, … - Épisode 1 » / « … - Épisode 2 ») donneraient le même fichier, et
    l'un des deux serait perdu : seuls ceux-là reçoivent un suffixe tiré du titre complet. Les
    autres noms ne changent pas, pour que les fichiers déjà téléchargés restent reconnus.
    Deux titres identiques à la ponctuation près restent un seul épisode (doublon du flux)."""
    groups: dict = {}
    for ep in episodes:
        groups.setdefault(match_key(safe_name(ep["title"]), numbered=False), []).append(ep)
    for eps in groups.values():
        fulls = {match_key(safe_name(ep["title"], max_len=10**6), numbered=False) for ep in eps}
        for ep in eps:
            ep["stem"] = _long_stem(ep["title"]) if len(fulls) > 1 else safe_name(ep["title"])
    return episodes


def dedupe_episodes(episodes: list) -> list:
    """Retire les doublons du flux, c'est-à-dire les épisodes qui aboutissent au même fichier
    (« Les magiques Rennes de Noël » et « … ! » dans Wild). On garde le premier dans l'ordre de
    la liste. Sinon, ce fichier unique recevrait tour à tour les deux numéros d'ordre : renommé à
    chaque lancement, et pack régénéré pour rien."""
    seen, out = set(), []
    for ep in episodes:
        key = match_key(ep_stem(ep), numbered=False)
        if key not in seen:
            seen.add(key)
            out.append(ep)
    return out


def ep_stem(ep: dict) -> str:
    return ep.get("stem") or safe_name(ep["title"])


def adopt_renamed(out_dir: Path, episodes: list) -> int:
    """Quand un titre long entre dans un dossier ou en sort (rangé ailleurs, exclu), une collision
    apparaît ou disparaît, et le nom attendu de l'autre épisode change (cf. assign_stems). On
    renomme son fichier au lieu de le télécharger une seconde fois."""
    renamed = 0
    for ep in episodes:
        if len(safe_name(ep["title"])) < 60 or find_existing(out_dir, ep["title"], ep_stem(ep)):
            continue
        for stem in (safe_name(ep["title"]), _long_stem(ep["title"])):
            old = find_existing(out_dir, ep["title"], stem)
            try:
                same = old and title_key(str(ID3(old)["TIT2"])) == title_key(ep["title"])
            except Exception:
                same = False
            if same:
                old.rename(out_dir / f"{old.stem.split('_')[0]}_{ep_stem(ep)}.mp3")
                renamed += 1
                break
    return renamed


def find_existing(out_dir: Path, title: str, stem: Optional[str] = None) -> Optional[Path]:
    """Cherche un MP3 existant par titre (ou par `stem`, cf. assign_stems), quel que soit son
    préfixe numérique."""
    target = match_key(stem or safe_name(title), numbered=False)
    for f in out_dir.glob("*.mp3"):
        if match_key(f.stem) == target:
            return f
    return None


# --- Ordre « episode » ---
#
# Motifs de numérotation, testés dans l'ordre sur le titre normalisé (minuscules, sans accents).
# Chacun donne la clé de la série (ce qui identifie ses épisodes entre eux) et le numéro.
_EPISODE_PATTERNS = [
    # « Cendrillon [S01 - EP08] », « S4E01 », « S02E03 » : la série est la saison
    (re.compile(r"\bs(\d+)\s*-?\s*ep?\s*(\d+)"), lambda m, t: (f"saison {int(m.group(1))}", int(m.group(2)))),
    # « 10. Qui apprivoise qui » : toute la liste est une même série
    (re.compile(r"^\s*(\d+)\s*[.)]\s"), lambda m, t: ("", int(m.group(1)))),
    # « Les Odyssées du Louvre 3/15 : … »
    (re.compile(r"(\d+)\s*/\s*\d+"), lambda m, t: (t[:m.start()], int(m.group(1)))),
    # « … - Épisode 2 », « (Ep.1) », « Ép1 », « EP03 … », « (2e épisode) », « (Partie 2) »,
    # « PART 1 … », « 1ère partie »
    (re.compile(r"(?:\bepisode|\bep\.?|\bpart(?:ie)?)\s*(\d+)|\((\d+)(?:er|e|eme)\s+episode\)"
                r"|\b(\d+)(?:ere|eme|e)\s+partie"),
     lambda m, t: (t[:m.start()] or _series_after(t[m.end():]), int(m.group(1) or m.group(2) or m.group(3)))),
    # « Chap. 12 - Tom Sawyer », « Chapitre 7 et 8 - … », « Chapitres 2 et 3 - … »
    (re.compile(r"^chap(?:itres?)?\.?\s*(\d+)(?:\s+et\s+\d+)?"), lambda m, t: (_series_after(t[m.end():]), int(m.group(1)))),
]


def _series_after(rest: str) -> str:
    """Nom de série quand le numéro est en tête (« EP01 Mystère au camping - Dimanche : … ») : le
    texte qui suit, jusqu'au premier séparateur. Sans ça, tous les « EP01 … » d'une section
    (Bolduc, Chili…) formeraient une seule et même série."""
    rest = rest.strip(" -:,")
    return re.split(r"\s+-\s+|\s*:\s|,|\s\(", rest)[0]


def episode_number(title: str):
    """(clé de série, numéro) si le titre porte un numéro d'épisode, sinon None."""
    t = normalize(title).strip()
    for pattern, key in _EPISODE_PATTERNS:
        m = pattern.search(t)
        if m:
            series, num = key(m, t)
            return series.strip(" -:,([").strip(), num
    return None


def episode_order(episodes: list) -> list:
    """Remet chaque série dans l'ordre de ses numéros d'épisode, à la place de son épisode le plus
    récent. Les épisodes sans numéro gardent leur place (du plus récent au plus ancien). Trier
    simplement par numéro mélangerait les séries d'un même thème (tous les « 1/x » en tête)."""
    groups: dict = {}
    for ep in episodes:
        n = episode_number(ep["title"])
        groups.setdefault(n[0] if n else id(ep), []).append((n[1] if n else 0, ep))
    out, done = [], set()
    for ep in episodes:  # du plus récent au plus ancien
        n = episode_number(ep["title"])
        key = n[0] if n else id(ep)
        if key in done:
            continue
        done.add(key)
        out += [e for _, e in sorted(groups[key], key=lambda x: (x[0], x[1]["timestamp"]))]
    return out


def renumber_files(out_dir: Path, episodes: list) -> int:
    """Renomme les fichiers pour qu'ils suivent l'ordre de `episodes` (après un ajout, ou un
    changement d'ordre). Renvoie le nombre de fichiers renommés. Sans risque d'écrasement : le
    nom contient le titre, donc deux épisodes n'ont jamais le même nom cible."""
    renamed = 0
    pad = len(str(len(episodes)))
    for idx, ep in enumerate(episodes, start=1):
        existing = find_existing(out_dir, ep["title"], ep_stem(ep))
        if not existing:
            continue
        expected = out_dir / f"{str(idx).zfill(pad)}_{ep_stem(ep)}.mp3"
        # Comparer en NFC : le partage SMB renvoie les noms accentués en NFD, et ils
        # paraîtraient toujours différents (pack régénéré à chaque lancement pour rien)
        if unicodedata.normalize("NFC", existing.name) != unicodedata.normalize("NFC", expected.name):
            existing.rename(expected)
            renamed += 1
    return renamed


def fetch_episode(ep: Episode, mp3_path: Path) -> bool:
    """Télécharge un épisode en MP3, avec sa pochette, son titre et sa date. False s'il n'a pas d'audio."""
    audio_url = ep["audio"]() if callable(ep["audio"]) else ep["audio"]
    if not audio_url:
        return False
    tmp_audio = mp3_path.with_name(f"_tmp_{mp3_path.stem[:8]}.audio")
    tmp_img = tmp_audio.with_suffix(".jpg")
    try:
        download_file(audio_url, tmp_audio)
        cover = None
        if ep["image_url"]:
            try:
                download_file(ep["image_url"], tmp_img)
                cover = tmp_img
            except Exception:
                pass
        date_str = datetime.fromtimestamp(ep["timestamp"]).strftime("%Y-%m-%d")
        convert_to_mp3(tmp_audio, mp3_path, ep["title"], date_str, cover)
        return True
    except BaseException:
        # Y compris Ctrl-C : un MP3 à moitié écrit serait pris pour un épisode déjà
        # téléchargé au lancement suivant, et ne serait jamais refait.
        mp3_path.unlink(missing_ok=True)
        raise
    finally:
        tmp_audio.unlink(missing_ok=True)
        tmp_img.unlink(missing_ok=True)


def sync_folder(episodes: list, out_dir: Path, cover_url: Optional[str] = None) -> int:
    """Télécharge dans out_dir les épisodes absents, renumérote, et renvoie le nombre de fichiers
    ajoutés ou renommés (le pack est à régénérer s'il est non nul).
    `episodes` doit être trié du plus récent au plus ancien (le plus récent = 01_)."""
    episodes = dedupe_episodes(assign_stems(episodes))
    total = len(episodes)
    out_dir.mkdir(parents=True, exist_ok=True)
    download_show_cover(cover_url, out_dir)

    pad = len(str(total))
    new_count = adopt_renamed(out_dir, episodes)

    for idx, ep in enumerate(episodes, start=1):
        title = ep["title"]
        date_str = datetime.fromtimestamp(ep["timestamp"]).strftime("%Y-%m-%d")
        num = str(idx).zfill(pad)

        if find_existing(out_dir, title, ep_stem(ep)):
            continue

        print(f"[{idx}/{total}] {title} ({date_str})")

        mp3_path = out_dir / f"{num}_{ep_stem(ep)}.mp3"
        try:
            if not fetch_episode(ep, mp3_path):
                print(f"  → Pas d'audio disponible, épisode ignoré")
                continue
            print(f"  → {mp3_path.name}")
            new_count += 1
        except Exception as e:
            print(f"  → Erreur : {e}")

    # Toujours : l'ordre peut changer sans nouvel épisode (option « order »)
    renamed = renumber_files(out_dir, episodes)

    expected = {match_key(ep_stem(ep), numbered=False) for ep in episodes}
    orphans = [f.name for f in out_dir.glob("*.mp3") if match_key(f.stem) not in expected]
    if orphans:
        print(f"  ⚠ {len(orphans)} fichier(s) absent(s) du flux ou exclu(s) par le filtre, "
              f"conservé(s) mais à vérifier : {', '.join(orphans[:3])}{'…' if len(orphans) > 3 else ''}")

    return new_count + renamed


# --- Main ---

def main() -> None:
    if len(sys.argv) < 2:
        show_id, show_title = pick_show_interactively()
        out_dir = Path(safe_folder_name(show_title))
        show_title, cover, episodes = radiofrance_episodes(show_id, show_title)
    else:
        podcast_url = sys.argv[1].rstrip("/")
        if "radiofrance.fr" in podcast_url:
            slug = podcast_url.split("/")[-1]
            print(f"Recherche du podcast '{slug}'...")
            show_id, show_title = get_show_id(slug)
            print(f"Trouvé : {show_title} (id: {show_id})")
            print("Récupération des épisodes...")
            show_title, cover, episodes = radiofrance_episodes(show_id, show_title)
            default_dir = slug
        else:
            print("Lecture du flux RSS...")
            show_title, cover, episodes = rss_episodes(podcast_url)
            default_dir = safe_folder_name(show_title)
        out_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(default_dir)

    print(f"{len(episodes)} épisode(s) trouvé(s)\n")
    new_count = sync_folder(episodes, out_dir, cover)
    print(f"\nTerminé. {new_count} nouvel(aux) épisode(s). Fichiers dans : {out_dir.resolve()}")


if __name__ == "__main__":
    main()
