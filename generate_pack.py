#!/usr/bin/env python3
"""
Génère un pack d'histoire Telmi à partir d'un dossier de fichiers MP3.
Usage: python3 generate_pack.py <dossier_mp3>
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
import zipfile
from pathlib import Path
from typing import Optional

from mutagen.id3 import ID3
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

# Chemins propres à la machine : les valeurs par défaut sont celles du Mac, les variables
# d'environnement TELMI_* servent ailleurs (conteneur Docker sur Harbour, voir Dockerfile).
_MAC_PIPER = Path.home() / "Library/Python/3.9/bin/piper"
PIPER_BIN = Path(os.environ.get("TELMI_PIPER")
                 or (str(_MAC_PIPER) if _MAC_PIPER.exists() else shutil.which("piper") or _MAC_PIPER))
# Le modèle .onnx n'est pas versionné (il vient de Telmi Sync) : son .onnx.json doit être à côté
MODELS_DIR = Path(os.environ.get("TELMI_MODELS", Path(__file__).parent / "piper_models"))
BEATRICE_MODEL = MODELS_DIR / "fr_FR-beatrice.onnx"
IMAGE_SIZE = (640, 480)
CARTOUCHE_RATIO = 0.17
# Helvetica n'existe que sur macOS. Ailleurs, TELMI_FONT désigne une police grasse
# (Liberation Sans Bold dans le conteneur : mêmes proportions qu'Helvetica).
FONT_PATH = os.environ.get("TELMI_FONT", "/System/Library/Fonts/Helvetica.ttc")
FONT_BOLD_INDEX = 1 if FONT_PATH.endswith(".ttc") else 0  # Helvetica.ttc : le gras est en 1


# --- TTS ---

# Cache des audios TTS : un même texte lu par la même voix donne toujours le même MP3. Sans lui,
# régénérer un gros pack (Wild, Les Odyssées) refait des centaines de synthèses identiques.
# La clé ne dépend que du nom du modèle et du texte : le cache du Mac sert tel quel ailleurs.
TTS_CACHE = Path(os.environ.get("TELMI_TTS_CACHE", Path.home() / "Library/Caches/telmi-tts"))


def tts(text: str, output_mp3: Path) -> None:
    key = hashlib.sha1(f"{BEATRICE_MODEL.name}\0{text}".encode()).hexdigest()
    cached = TTS_CACHE / f"{key}.mp3"
    if cached.is_file():
        shutil.copyfile(cached, output_mp3)
        return
    wav = output_mp3.with_suffix(".wav")
    subprocess.run(
        [str(PIPER_BIN), "--model", str(BEATRICE_MODEL), "--output_file", str(wav)],
        input=text.encode(),
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["ffmpeg", "-i", str(wav), "-ar", "44100", "-codec:a", "libmp3lame",
         "-b:a", "128k", str(output_mp3), "-y", "-loglevel", "quiet"],
        check=True,
    )
    wav.unlink()
    TTS_CACHE.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(output_mp3, cached)


# --- MP3 metadata ---

def extract_cover(mp3_path: Path) -> Optional[bytes]:
    try:
        tags = ID3(mp3_path)
        for key in tags:
            if key.startswith("APIC"):
                return tags[key].data
    except Exception:
        pass
    return None


def extract_date(mp3_path: Path) -> str:
    """Date de publication (tag TDRC écrit par download_podcast.py, AAAA-MM-JJ), "" si absente."""
    try:
        tags = ID3(mp3_path)
        if "TDRC" in tags:
            return str(tags["TDRC"]).strip()
    except Exception:
        pass
    return ""


def extract_title(mp3_path: Path) -> str:
    try:
        tags = ID3(mp3_path)
        if "TIT2" in tags:
            return str(tags["TIT2"]).strip()
    except Exception:
        pass
    return mp3_path.stem


def short_title(title: str, cut: Optional[list] = None) -> str:
    """Titre écrit et lu par la boîte : sans les textes de `cut` (casse et apostrophes ignorées),
    ni les émojis, que la police n'a pas et que la voix ne sait pas lire."""
    out = title
    for text in cut or []:
        words = [re.sub(r"['’]", "['’]", re.escape(w)) for w in text.split()]
        if words:
            out = re.sub(r"\s+".join(words), " ", out, flags=re.IGNORECASE)
    out = "".join(c for c in out if not (ord(c) > 0x2190 and unicodedata.category(c) in ("So", "Sk"))   # garde « ° »
                  and c not in "\u200d\ufe0f\u20e3")
    out = re.sub(r"\s+", " ", out)
    if cut and out.strip() != re.sub(r"\s+", " ", title).strip():
        out = re.sub(r"^[\s\-–—:,|·]+|[\s\-–—:,|·]+$", "", out)
    return out.strip() or title


def strip_section_prefix(title: str, section_title: str) -> str:
    """« Tina et le serpent à plumes 3/10 : L'île » → « 3/10 : L'île » dans la section
    « Tina et le serpent à plumes » : le titre de la section est déjà annoncé."""
    def norm(text: str) -> str:
        text = unicodedata.normalize("NFD", text.replace("\xa0", " "))
        return "".join(c for c in text if not unicodedata.combining(c)).casefold()
    # En NFC, un caractère accentué reste un seul caractère une fois l'accent retiré : on peut
    # couper le titre à la longueur de celui de la section avant de comparer
    title_nfc = unicodedata.normalize("NFC", title)
    n = len(unicodedata.normalize("NFC", section_title))
    if norm(title_nfc[:n]) != norm(section_title):
        return title
    rest = title_nfc[n:].lstrip(" :-–—,.")
    return rest or title


# --- Images ---

def _load_font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(FONT_PATH, size, index=FONT_BOLD_INDEX)
    except Exception:
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    words = text.split()
    lines, current = [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textbbox((0, 0), candidate, font=font)[2] > max_width and current:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


# À augmenter quand l'aspect des packs change : update.py refait alors une fois tous les packs.
LOOK = 2


def fit_image(cover_data: Optional[bytes], size: tuple) -> Image.Image:
    """L'image entière, sans la déformer, centrée dans `size`. Ce qui reste (les côtés, pour une
    pochette carrée sur l'écran 4:3 de la boîte) est rempli par ses propres bords, floutés."""
    if not cover_data:
        return Image.new("RGB", size, (180, 180, 180))
    img = Image.open(io.BytesIO(cover_data)).convert("RGB")
    inside = ImageOps.contain(img, size, Image.LANCZOS)
    if inside.size == tuple(size):
        return inside
    # Le flou se calcule en petit : même résultat, bien plus vite
    small = (size[0] // 8, size[1] // 8)
    out = ImageOps.fit(img, small, Image.LANCZOS).filter(ImageFilter.GaussianBlur(5)).resize(size, Image.BICUBIC)
    out.paste(inside, ((size[0] - inside.width) // 2, (size[1] - inside.height) // 2))
    return out


def make_cover_image(cover_data: Optional[bytes], output_path: Path, size: tuple = IMAGE_SIZE) -> None:
    fit_image(cover_data, size).save(output_path, "PNG")


def make_image(cover_data: Optional[bytes], title: str, output_path: Path) -> None:
    w, h = IMAGE_SIZE

    img = Image.new("RGB", IMAGE_SIZE, "white")
    # L'image tient au-dessus du cartouche : dessous, il en cacherait le bas
    img.paste(fit_image(cover_data, (w, h - int(h * CARTOUCHE_RATIO))), (0, 0))
    draw = ImageDraw.Draw(img)

    cartouche_h = int(h * CARTOUCHE_RATIO)
    cartouche_y = h - cartouche_h

    # Cartouche blanc avec fine bordure grise en haut
    draw.rectangle([(0, cartouche_y), (w, h)], fill="white")
    draw.line([(0, cartouche_y), (w, cartouche_y)], fill=(200, 200, 200), width=2)

    for font_size in range(32, 15, -2):   # un titre long est écrit plus petit
        font = _load_font(font_size)
        lines = _wrap_text(draw, title, font, w - 40)
        line_height = draw.textbbox((0, 0), "Ag", font=font)[3] + 4
        total_h = line_height * len(lines) - 4
        if total_h <= cartouche_h - 8:
            break
    y = cartouche_y + (cartouche_h - total_h) / 2

    for line in lines:
        text_w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(((w - text_w) / 2, y), line, fill="black", font=font)
        y += line_height

    img.save(output_path, "PNG")


# --- Nodes ---

def generate_nodes(episode_counts: list, grouped: bool = False, refs: Optional[list] = None) -> dict:
    """`episode_counts` donne le nombre d'épisodes de chaque section. Sans `grouped`, une seule
    section et le menu mène directement aux épisodes ; avec, le menu mène à la liste des sections
    (stages `sN_choice`) et chaque section à sa propre liste d'épisodes (`sN_episodes`).
    `refs[s]`, s'il est donné, liste pour chaque épisode de la section s le nom de base de ses
    fichiers (`sK_epJ`) : la section réutilise alors image, titre et audio d'une autre section
    sans les dupliquer (section « Nouveautés »)."""
    stages: dict = {}
    actions: dict = {}

    stages["menu"] = {
        "image": "menu.png",
        "audio": "menu.mp3",
        "ok": {"action": "sections" if grouped else "episodes", "index": 0},
        "home": {"action": "end", "index": 0},
        "control": {"ok": True, "home": True, "autoplay": True},
    }

    section_stage_ids = []
    for s, episode_count in enumerate(episode_counts):
        prefix = f"s{s}_" if grouped else ""
        episodes_action = f"{prefix}episodes"
        if grouped:
            stages[f"s{s}_choice"] = {
                "image": f"s{s}.png",
                "audio": f"s{s}_title.mp3",
                "ok": {"action": episodes_action, "index": 0},
                "home": {"action": "start", "index": 0},
                "control": {"ok": True, "home": True, "autoplay": False},
            }
            section_stage_ids.append(f"s{s}_choice")
        # HOME depuis la liste des épisodes : retour à la section en cours, ou au menu
        back = {"action": "sections", "index": s} if grouped else {"action": "start", "index": 0}

        choice_stage_ids = []
        for i in range(episode_count):
            ep = f"{prefix}ep{i}"
            res = refs[s][i] if refs and refs[s] else ep  # nom de base des fichiers
            next_index = (i + 1) % episode_count

            stages[f"{ep}_choice"] = {
                "image": f"{res}.png",
                "audio": f"{res}_title.mp3",
                "ok": {"action": f"play_{ep}", "index": 0},
                "home": back,
                "control": {"ok": True, "home": True, "autoplay": False},
            }
            stages[f"{ep}_content"] = {
                "image": None,
                "audio": f"{res}.mp3",
                "ok": {"action": episodes_action, "index": next_index},
                "home": {"action": episodes_action, "index": i},
                "control": {"ok": True, "home": True, "autoplay": True},
            }

            choice_stage_ids.append(f"{ep}_choice")
            actions[f"play_{ep}"] = [{"stage": f"{ep}_content"}]
        actions[episodes_action] = [{"stage": sid} for sid in choice_stage_ids]

    actions["start"] = [{"stage": "menu"}]
    if grouped:
        actions["sections"] = [{"stage": sid} for sid in section_stage_ids]
    actions["end"] = []

    return {
        "startAction": {"action": "start", "index": 0},
        "inventory": [],
        "stages": stages,
        "actions": actions,
    }


# --- Pack ---

def pack_slug(pack_title: str) -> str:
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in pack_title).strip().replace(" ", "_")


def build_pack(input_dir: Path, pack_title: str, menu_question: str,
               pack_uuid: Optional[str] = None, version: int = 1,
               cover: Optional[Path] = None, title_cut: Optional[list] = None) -> Path:
    """Génère <titre>_pack/ et <titre>.zip à côté de input_dir et renvoie le chemin du ZIP.
    Garder le même `pack_uuid` d'une génération à l'autre identifie le pack comme une mise à
    jour du précédent (avec `version` incrémentée) plutôt que comme un nouveau pack."""
    return _build([(pack_title, input_dir)], False, input_dir.parent, pack_title, menu_question,
                  pack_uuid, version, cover=cover, title_cut=title_cut)


LATEST_TITLE = "Nouveautés"


def build_grouped_pack(sections: list, out_base: Path, pack_title: str, menu_question: str,
                       pack_uuid: Optional[str] = None, version: int = 1, latest: int = 0,
                       cover: Optional[Path] = None, title_cut: Optional[list] = None) -> Path:
    """Comme build_pack, mais regroupe plusieurs dossiers de MP3 dans un même pack : on choisit
    d'abord la section, puis l'épisode. `sections` est une liste de (titre, dossier), dans l'ordre
    du menu. Le pack et le ZIP sont créés dans out_base. Avec `latest` > 0, une section
    « Nouveautés » en tête du menu reprend les `latest` épisodes les plus récents, toutes sections
    confondues (sans dupliquer leurs fichiers). `cover` : image du pack, sinon celle de la première
    section."""
    return _build(sections, True, out_base, pack_title, menu_question, pack_uuid, version, latest, cover, title_cut)


def _build(sections: list, grouped: bool, out_base: Path, pack_title: str, menu_question: str,
           pack_uuid: Optional[str], version: int, latest: int = 0, cover: Optional[Path] = None,
           title_cut: Optional[list] = None) -> Path:
    # Extraction des métadonnées
    section_episodes = []
    for section_title, input_dir in sections:
        mp3_files = sorted(input_dir.glob("*.mp3"))
        if not mp3_files:
            raise ValueError(f"Aucun fichier MP3 trouvé dans {input_dir}")
        episodes = []
        for f in mp3_files:
            title = extract_title(f)
            if grouped:
                title = strip_section_prefix(title, section_title)
            title = short_title(title, title_cut)
            # Pas les pochettes : gardées ensemble, celles de Wild pesaient 600 Mo (OOM le 2026-12-22)
            episodes.append({"path": f, "title": title, "date": extract_date(f)})
        section_episodes.append(episodes)

    # Section « Nouveautés » : elle occupe l'index 0, les vraies sections sont décalées de 1
    offset = 1 if grouped and latest else 0
    news = []
    if offset:
        dated = [(ep["date"], s, i) for s, eps in enumerate(section_episodes) for i, ep in enumerate(eps)]
        # le plus récent d'abord ; à date égale, l'ordre des sections et des dossiers
        dated.sort(key=lambda d: (d[0], -d[1], -d[2]), reverse=True)
        news = [(s, i) for _, s, i in dated[:latest]]

    # Prépare le dossier de sortie (vidé : un épisode retiré ne doit pas rester dans le pack)
    safe_name = pack_slug(pack_title)
    out_dir = out_base / f"{safe_name}_pack"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    audios_dir = out_dir / "audios"
    images_dir = out_dir / "images"
    audios_dir.mkdir(parents=True)
    images_dir.mkdir()

    def prefix(s: int) -> str:
        """Préfixe des fichiers de la vraie section s (décalée si « Nouveautés » est présente)."""
        return f"s{s + offset}_" if grouped else ""

    print("Épisodes détectés :")
    if news:
        print(f"  [{LATEST_TITLE}]")
        for k, (s, i) in enumerate(news):
            print(f"  {k+1}. {section_episodes[s][i]['title']} ({section_episodes[s][i]['date']})")
    for s, ((section_title, _), episodes) in enumerate(zip(sections, section_episodes)):
        if grouped:
            print(f"  [{section_title}]")
        for i, ep in enumerate(episodes):
            print(f"  {i+1}. {ep['title']}")

    # Images
    print("\nGénération des images...")
    source_title_png = sections[0][1] / "title.png"
    if cover:
        pack_cover = cover.read_bytes()
        print("  Couverture : celle du podcast")
    elif source_title_png.exists():
        pack_cover = source_title_png.read_bytes()
        print(f"  Couverture : title.png trouvé dans le dossier source")
    else:
        pack_cover = extract_cover(section_episodes[0][0]["path"])
    # Comme Telmi Sync : title.png en 640×480 (l'image affichée par la boîte) et cover.png en
    # 512×512 (la pochette carrée, déclarée dans metadata.json). Un title.png carré s'affiche mal.
    make_cover_image(pack_cover, out_dir / "title.png")
    make_cover_image(pack_cover, out_dir / "cover.png", size=(512, 512))
    make_cover_image(pack_cover, images_dir / "menu.png")
    print(f"  title.png / cover.png / menu.png")
    if news:
        make_image(pack_cover, LATEST_TITLE, images_dir / "s0.png")
        print(f"  s0.png : {LATEST_TITLE}")

    for s, ((section_title, input_dir), episodes) in enumerate(zip(sections, section_episodes)):
        if grouped:
            section_png = input_dir / "title.png"
            section_cover = section_png.read_bytes() if section_png.exists() else extract_cover(episodes[0]["path"])
            make_image(section_cover, section_title, images_dir / f"s{s + offset}.png")
            print(f"  s{s + offset}.png : {section_title}")
        for i, ep in enumerate(episodes):
            make_image(extract_cover(ep["path"]), ep["title"], images_dir / f"{prefix(s)}ep{i}.png")
            print(f"  {prefix(s)}ep{i}.png : {ep['title']}")

    # TTS
    print("\nGénération des audios TTS (Béatrice)...")
    tts(pack_title, out_dir / "title.mp3")
    print(f"  title.mp3 : {pack_title}")
    tts(menu_question, audios_dir / "menu.mp3")
    print(f"  menu.mp3  : {menu_question}")
    if news:
        tts(LATEST_TITLE, audios_dir / "s0_title.mp3")
        print(f"  s0_title.mp3 : {LATEST_TITLE}")

    for s, ((section_title, _), episodes) in enumerate(zip(sections, section_episodes)):
        if grouped:
            tts(section_title, audios_dir / f"s{s + offset}_title.mp3")
            print(f"  s{s + offset}_title.mp3 : {section_title}")
        for i, ep in enumerate(episodes):
            tts(ep["title"], audios_dir / f"{prefix(s)}ep{i}_title.mp3")
            print(f"  {prefix(s)}ep{i}_title.mp3 : {ep['title']}")

    # Copie des épisodes
    print("\nCopie des épisodes audio...")
    for s, episodes in enumerate(section_episodes):
        for i, ep in enumerate(episodes):
            shutil.copy2(ep["path"], audios_dir / f"{prefix(s)}ep{i}.mp3")
            print(f"  {prefix(s)}ep{i}.mp3 ← {ep['path'].name}")

    # metadata.json
    metadata = {
        "title": pack_title,
        "uuid": pack_uuid or str(uuid.uuid4()),
        "image": "cover.png",
        "version": str(version),
        "description": "",
        "age": 3,
    }
    (out_dir / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))

    # nodes.json
    counts = [len(eps) for eps in section_episodes]
    refs = None
    if news:
        counts = [len(news)] + counts
        refs = [[f"{prefix(s)}ep{i}" for s, i in news]] + [None] * len(section_episodes)
    nodes = generate_nodes(counts, grouped, refs)
    (out_dir / "nodes.json").write_text(json.dumps(nodes, ensure_ascii=False, indent=2))

    # ZIP
    print("\nCréation du ZIP...")
    zip_path = out_base / f"{safe_name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in out_dir.rglob("*"):
            if file_path.is_file():
                zf.write(file_path, file_path.relative_to(out_dir))

    print(f"\nPack généré : {zip_path}")
    print(f"Dossier     : {out_dir}")
    return zip_path


# --- Main ---

DEFAULT_QUESTION = "Quelle histoire veux-tu écouter ?"


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 generate_pack.py <dossier_mp3>")
        sys.exit(1)

    input_dir = Path(sys.argv[1]).resolve()
    if not input_dir.is_dir():
        print(f"Erreur : {input_dir} n'est pas un dossier")
        sys.exit(1)

    mp3_count = len(list(input_dir.glob("*.mp3")))
    if not mp3_count:
        print("Aucun fichier MP3 trouvé dans ce dossier")
        sys.exit(1)

    print(f"{mp3_count} fichier(s) MP3 trouvé(s)\n")

    suggested = input_dir.name
    pack_title = input(f"Titre du pack [{suggested}] : ").strip() or suggested

    menu_question = input(f"Question du menu [{DEFAULT_QUESTION}] : ").strip() or DEFAULT_QUESTION

    build_pack(input_dir, pack_title, menu_question)


if __name__ == "__main__":
    main()
