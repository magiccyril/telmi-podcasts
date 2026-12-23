#!/usr/bin/env python3
"""
Repère les annonces qu'aucune coupe n'a vues, à la fin, au milieu ou après la pub du début, en
comparant la durée de chaque MP3 à celle qu'annonce le flux RSS.

La plateforme (Acast, Audiomeans…) insère ces annonces au téléchargement et en change à chaque fois :
plutôt que de découper le fichier, on retélécharge l'épisode. La nouvelle version ne remplace
l'ancienne que si, une fois sa pub du début coupée, elle fait la durée annoncée.
"""

import contextlib
import io
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from mutagen.id3 import ID3, TXXX
from mutagen.mp3 import MP3

from download_podcast import ep_stem, fetch_episode, find_existing
from intro import NO_AD, TAG, add_tag, find_offset, trim_file

TOLERANCE = 3.0        # un épisode sans annonce fait 0 à 1,5 s de plus que la durée du flux
TRIES = 2              # retéléchargements par épisode et par mise à jour
MAX_TRIES = 10         # soit cinq mises à jour ; ensuite, l'épisode est signalé au backoffice
LENGTH_TAG = "telmi_duree"   # TXXX « <essais> <secondes en trop> », sur les seuls épisodes trop longs
CLEAN = "duree 0 pas de pub"


class Budget:
    """Temps consacré aux retéléchargements dans une mise à jour : ils ne doivent pas la bloquer."""

    def __init__(self, seconds: Optional[float] = None):
        self.seconds = float(os.environ.get("TELMI_REPAIR_MINUTES", 60)) * 60 if seconds is None else seconds
        self.used = 0.0
        self.waiting = 0   # épisodes remis à la prochaine mise à jour

    def left(self) -> bool:
        return self.used < self.seconds


def _text(tags, name: str) -> str:
    frame = tags.get(f"TXXX:{name}") if tags else None
    return str(frame.text[0]) if frame else ""


def parse_state(text: str) -> tuple:
    """(essais déjà faits, secondes en trop) d'après le tag."""
    try:
        tries, extra = text.split()
        return int(tries), float(extra)
    except ValueError:
        return 0, 0.0


def _candidate(ep: dict, current: Path, folder: Path, cut: Optional[Callable]) -> Optional[Path]:
    """Retélécharge l'épisode et coupe sa pub du début. None si sa durée n'est toujours pas la bonne."""
    want = ep["duration"]
    fresh = folder / current.name
    fetch_episode(ep, fresh)
    extra = MP3(fresh).info.length - want
    if abs(extra) <= TOLERANCE:
        add_tag(fresh, TAG, CLEAN)
        return fresh
    if extra < 0:
        return None
    if cut:   # générique ou témoins, comme pour un nouvel épisode
        whole = folder / "entier"
        shutil.copyfile(fresh, whole)
        with contextlib.redirect_stdout(io.StringIO()):   # ses alertes ne concernent que cet essai
            cut(folder)
        mark = _text(ID3(fresh), TAG)
        if abs(MP3(fresh).info.length - want) <= TOLERANCE and "introuvable" not in mark and "non mesurée" not in mark:
            return fresh
        os.replace(whole, fresh)
    # Tout le surplus est-il au début ? Oui si l'épisode actuel, du début à la fin, s'y retrouve
    # décalé d'autant
    start = find_offset(current, fresh, extra, want, TOLERANCE)
    if start is None:
        return None
    trim_file(fresh, start)
    if abs(MP3(fresh).info.length - want) > TOLERANCE:
        return None
    add_tag(fresh, TAG, f"duree {start:.2f} coupe auto")
    return fresh


def repair(episodes: list, out_dir: Path, cut: Optional[Callable], budget: Budget, indent: str = "  ") -> tuple:
    """Remplace les épisodes trop longs de `out_dir`. `cut(dossier)` coupe la pub du début des MP3
    d'un dossier. Renvoie (nombre de fichiers remplacés, noms de ceux qu'il faut écouter)."""
    done, stuck = 0, []
    for ep in episodes:
        path = find_existing(out_dir, ep["title"], ep_stem(ep)) if ep.get("duration") else None
        if path is None:
            continue
        audio = MP3(path)
        mark = _text(audio.tags, TAG)
        if mark.startswith(NO_AD):   # vérifié à l'écoute
            continue
        extra = audio.info.length - ep["duration"]
        if extra <= TOLERANCE:
            if extra >= -TOLERANCE and ("introuvable" in mark or "non mesurée" in mark):
                add_tag(path, TAG, CLEAN)   # rien à couper : l'alerte n'a pas lieu d'être
            continue
        tries, _ = parse_state(_text(audio.tags, LENGTH_TAG))
        if tries >= MAX_TRIES:
            stuck.append(path.name)
            continue
        if not budget.left():
            budget.waiting += 1
            continue
        began = time.monotonic()
        found = None
        with tempfile.TemporaryDirectory(prefix="telmi-duree-") as tmp:
            for n in range(TRIES):
                tries += 1
                folder = Path(tmp) / str(n)
                folder.mkdir()
                try:
                    found = _candidate(ep, path, folder, cut)
                except Exception as err:   # réseau, fichier illisible : on garde l'épisode actuel
                    print(f"{indent}⚠ retéléchargement impossible ({err}) : {path.name}")
                    tries -= 1
                    break
                if found:
                    break
            if found:
                part = path.with_name(f".{path.name}.tmp")   # pas en .mp3 : jamais pris pour un épisode
                try:
                    shutil.copyfile(found, part)
                    os.replace(part, path)
                finally:
                    part.unlink(missing_ok=True)
        budget.used += time.monotonic() - began
        if found:
            done += 1
            print(f"{indent}✂ {extra:.0f} s d'annonces en trop, épisode remplacé : {path.name}")
            continue
        add_tag(path, LENGTH_TAG, f"{tries} {extra:.1f}")
        if tries >= MAX_TRIES:
            stuck.append(path.name)
    return done, stuck
