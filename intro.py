#!/usr/bin/env python3
"""
Coupe les pubs en début d'épisode : on cherche le générique de l'émission (un extrait de
référence de quelques secondes) au début de chaque MP3 et on supprime tout ce qui le précède.
Les pubs insérées au téléchargement (Acast…) changent de durée d'un épisode à l'autre, le
générique non.
"""

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Optional

import numpy as np
from mutagen.id3 import ID3, TXXX

SR = 8000
HOP = 400            # trames de 50 ms
SEARCH_SECONDS = 180  # on ne cherche le générique que dans les 3 premières minutes
REF_SECONDS = 5
SUITE_SECONDS = 20    # générique et ce qui suit, pour les épisodes qui commencent en plein milieu
THRESHOLD = 0.8      # corrélation : ~1 sur le générique, ~0,5 ailleurs
MARGIN = 0.3        # on coupe un peu avant le générique, pour ne pas en rogner le début
NO_AD = "manuel 0 "  # début du tag d'un épisode vérifié à l'écoute, sans pub
TAG = "telmi_intro"  # TXXX posé sur chaque MP3 examiné, pour ne pas le refaire


def _decode(path: Path, start: float = 0, duration: float = SEARCH_SECONDS) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "quiet", "-ss", str(start), "-t", str(duration), "-i", str(path),
         "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32)


def _features(samples: np.ndarray) -> np.ndarray:
    """Énergie (log) de 31 bandes de fréquence par trame de 50 ms : robuste au volume et à
    l'encodage, assez précis pour reconnaître un même passage."""
    n = len(samples) // HOP
    frames = samples[:n * HOP].reshape(n, HOP) * np.hanning(HOP)
    spec = np.abs(np.fft.rfft(frames, axis=1))[:, 5:160]
    bands = np.log1p(spec.reshape(n, 31, 5).sum(2))
    return bands - bands.mean(1, keepdims=True)


def ref_id(ref: Path) -> str:
    return hashlib.sha1(ref.read_bytes()).hexdigest()[:8]


def suite_path(ref: Path) -> Path:
    return ref.with_name(f"{ref.stem}.suite.wav")


def _extract(mp3: Path, start: float, seconds: float, out: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "quiet", "-y", "-ss", f"{start:.2f}", "-t", str(seconds), "-i", str(mp3),
         "-ac", "1", "-ar", str(SR), str(out)],
        check=True,
    )


def save_reference(mp3: Path, start: float, ref: Path) -> None:
    """Enregistre dans `ref` REF_SECONDS du générique de `mp3`, à partir de `start`, et à côté
    sa suite (SUITE_SECONDS), qui sert à reconnaître un épisode commençant en plein générique."""
    ref.parent.mkdir(parents=True, exist_ok=True)
    _extract(mp3, start, REF_SECONDS, ref)
    _extract(mp3, start, SUITE_SECONDS, suite_path(ref))


def _best_match(samples: np.ndarray, ref_feat: np.ndarray) -> tuple:
    """(score de corrélation, position en secondes) du passage le plus proche de `ref_feat`."""
    L = len(ref_feat)
    a = (ref_feat - ref_feat.mean()) / (ref_feat.std() + 1e-9)
    best_score, best_pos = -1.0, 0.0
    # Décalé d'une demi-trame, le même passage ne score plus que ~0,75 : on essaie plusieurs
    # calages de la grille de trames, tous les 10 ms.
    phases = 5
    for phase in range(phases):
        offset = phase * HOP // phases
        feat = _features(samples[offset:])
        if len(feat) < L:
            break
        windows = np.lib.stride_tricks.sliding_window_view(feat, (L, feat.shape[1]))[:, 0]
        mean = windows.mean(axis=(1, 2), keepdims=True)
        std = windows.std(axis=(1, 2), keepdims=True) + 1e-9
        scores = (((windows - mean) / std) * a).mean(axis=(1, 2))
        i = int(scores.argmax())
        if scores[i] > best_score:
            best_score, best_pos = float(scores[i]), (i * HOP + offset) / SR
    return best_score, best_pos


def best_match(mp3: Path, ref: Path) -> tuple:
    """(score, position) du générique `ref` dans les premières minutes de `mp3`."""
    return _best_match(_decode(mp3), _features(_decode(ref, duration=REF_SECONDS)))


class Intros:
    """Les génériques connus d'une source : il peut y en avoir plusieurs, car une émission en
    change au fil des saisons."""

    def __init__(self, refs: list):
        self.paths = refs
        self.refs = None   # chargés au premier épisode à examiner (le plus souvent, aucun)
        digest = hashlib.sha1()
        for ref in refs:
            digest.update(ref.read_bytes())
            if suite_path(ref).is_file():
                digest.update(suite_path(ref).read_bytes())
        # Un épisode « introuvable » est réexaminé quand cette empreinte change
        self.signature = digest.hexdigest()[:8]

    def _load(self) -> list:
        """[(empreinte, début du générique, [(seconde, morceau de sa suite)])]"""
        out = []
        for ref in self.paths:
            slices = []
            if suite_path(ref).is_file():
                suite = _decode(suite_path(ref), duration=SUITE_SECONDS)
                last = int(len(suite) / SR - REF_SECONDS)
                slices = [(s, _features(suite[s * SR:(s + REF_SECONDS) * SR])) for s in range(1, last + 1)]
            out.append((ref_id(ref), _features(_decode(ref, duration=REF_SECONDS)), slices))
        return out

    def locate(self, mp3: Path) -> Optional[tuple]:
        """(empreinte du générique, position), ou None. Position négative : l'épisode commence en
        plein générique, donc sans pub."""
        if self.refs is None:
            self.refs = self._load()
        samples = _decode(mp3)
        score, pos, rid = max((*_best_match(samples, start), rid) for rid, start, _ in self.refs)
        if score >= THRESHOLD:
            return rid, pos
        head = samples[:SUITE_SECONDS * SR]
        hits = []
        for rid, _, slices in self.refs:
            for s, feat in slices:
                score, pos = _best_match(head, feat)
                # À sa place : le générique aurait commencé avant l'épisode
                if score >= THRESHOLD and pos < s:
                    hits.append((score, rid, pos - s))
        if hits:
            _, rid, start = max(hits)
            return rid, start
        return None

    def checked(self, mp3: Path) -> bool:
        """Déjà tranché ? Un épisode reconnu, ou réglé à la main, l'est pour toujours : ajouter
        un générique ne fait réexaminer que les épisodes « introuvables » et les nouveaux."""
        try:
            frame = ID3(mp3).get(f"TXXX:{TAG}")
        except Exception:
            return False
        if frame is None:
            return False
        mark = str(frame.text[0])
        return "introuvable" not in mark or mark.startswith(self.signature)


def _mark(mp3: Path, value: str) -> None:
    add_tag(mp3, TAG, value)


def add_tag(mp3: Path, name: str, value: str) -> None:
    before = mp3.stat()
    tags = ID3(mp3)
    tags.add(TXXX(encoding=3, desc=name, text=[value]))
    tags.save(mp3)
    # Le son n'a pas changé : garder la date, sinon update.py régénérerait le pack (retouched)
    try:
        os.utime(mp3, ns=(before.st_atime_ns, before.st_mtime_ns))
    except PermissionError:
        pass   # fichier créé par un autre compte du NAS : au pire, une génération de trop


def trim_file(mp3: Path, start: float) -> None:
    """Coupe les `start` premières secondes, sans réencoder, en gardant les tags ID3."""
    tags = ID3(mp3)
    tmp = mp3.with_name(f"_trim_{mp3.name}")
    subprocess.run(
        ["ffmpeg", "-v", "quiet", "-y", "-ss", f"{start:.2f}", "-i", str(mp3),
         "-map", "0:a", "-c:a", "copy", "-map_metadata", "-1", str(tmp)],
        check=True,
    )
    tags.save(tmp)
    tmp.replace(mp3)


def trim_folder(folder: Path, refs: list, indent: str = "  ") -> int:
    """Coupe ce qui précède le générique (l'un de `refs`) dans chaque MP3 pas encore tranché.
    Renvoie le nombre de fichiers coupés. Un MP3 où aucun générique n'est trouvé n'est pas
    touché, et signalé une seule fois."""
    intros = Intros(refs)
    trimmed, missing = 0, []
    for mp3 in sorted(folder.glob("*.mp3")):
        if intros.checked(mp3):
            continue
        found = intros.locate(mp3)
        if found is None:
            missing.append(mp3.name)
            _mark(mp3, f"{intros.signature} introuvable")
            continue
        rid, start = found
        if start < 0:
            print(f"{indent}Pas de pub, l'épisode commence en plein générique : {mp3.name}")
            _mark(mp3, f"{rid} {start:.1f} pas de pub, générique entamé")
            continue
        if start - MARGIN >= 0.5:
            trim_file(mp3, start - MARGIN)
            trimmed += 1
            print(f"{indent}✂ {start - MARGIN:.1f} s coupées : {mp3.name}")
        _mark(mp3, f"{rid} {start:.1f}")
    if missing:
        print(f"{indent}⚠ générique introuvable, épisode laissé intact : {', '.join(missing)}")
    return trimmed


# --- Pubs sans générique : mesure par témoins ---
#
# Certaines séries n'ont pas de générique (« Encore une histoire ») : l'histoire commence juste
# après la pub. On compare alors l'épisode à des « témoins », d'autres épisodes du même flux
# téléchargés au même moment : la plateforme (Acast…) y a inséré la même pub. Le passage commun
# en tête, à la même position, est la pub.

WIN = 20               # fenêtres de 1 s, plus précises que les 5 s du générique
AD_MIN, AD_MAX = 10, 90
AGREE = 3.0            # deux témoins qui mesurent la pub doivent s'accorder à 3 s près


def _windows_1s(path: Path, duration: float = 150) -> np.ndarray:
    feat = _features(_decode(path, duration=duration))
    if len(feat) < WIN:
        return np.zeros((0, WIN * 31))
    w = np.lib.stride_tricks.sliding_window_view(feat, (WIN, feat.shape[1]))[:, 0]
    w = w.reshape(len(w), -1).astype(np.float64)
    w -= w.mean(1, keepdims=True)
    sd = w.std(1, keepdims=True)
    return np.where(sd > 0.05, w / np.maximum(sd, 1e-6), 0.0)  # silence : jamais d'accord


def shared_prefix(mp3: Path, witness: Path) -> float:
    """Durée (s) du passage identique en tête de `mp3` et de `witness`, à la même position
    (±0,2 s), par pas de 0,25 s. 0 si les deux ne commencent pas pareil."""
    F, R = _windows_1s(mp3), _windows_1s(witness)
    n = min(len(F), len(R))
    if not n:
        return 0.0
    ok = np.array([max(float(F[i] @ R[j]) / F.shape[1] for j in range(max(0, i - 4), min(n, i + 5))) >= THRESHOLD
                   for i in range(0, n, 5)])
    end = 0.0
    for k in range(len(ok)):
        if ok[k]:
            end = (k * 5 + WIN) * HOP / SR
        elif end > 0 and not ok[k:k + 12].any():  # 3 s sans correspondance : fin de la pub
            break
    return end


def measure_ad(mp3: Path, witnesses: list) -> tuple:
    """(durée de la pub ou None, mesures brutes). La pub est souvent faite de plusieurs spots :
    un témoin peut n'en partager qu'un (~14 s), d'où la plus grande mesure plausible. Si deux
    témoins donnent deux durées plausibles différentes, on ne tranche pas."""
    values = [shared_prefix(mp3, w) for w in witnesses]
    good = [v for v in values if AD_MIN <= v <= AD_MAX]
    if not good or max(good) - min(good) > AGREE:
        return None, values
    return max(good), values


def ad_missed(mp3: Path) -> bool:
    try:
        mark = str(ID3(mp3)[f"TXXX:{TAG}"].text[0])
    except Exception:
        return False
    return "introuvable" in mark or "non mesurée" in mark


def _tagged(mp3: Path) -> bool:
    try:
        return ID3(mp3).get(f"TXXX:{TAG}") is not None
    except Exception:
        return False


def trim_by_witnesses(folder: Path, get_witnesses, indent: str = "  ") -> tuple:
    """Coupe la pub des MP3 jamais examinés (sans tag `telmi_intro`), mesurée par témoins.
    `get_witnesses()` ne télécharge les témoins que s'il y a un épisode à traiter. Renvoie
    (nombre de fichiers coupés, noms des fichiers dont la pub n'a pas pu être mesurée)."""
    todo = [mp3 for mp3 in sorted(folder.glob("*.mp3")) if not _tagged(mp3)]
    if not todo:
        return 0, []
    witnesses = get_witnesses()
    trimmed, unresolved = 0, []
    for mp3 in todo:
        ad, values = measure_ad(mp3, witnesses)
        if ad is None:
            unresolved.append(mp3.name)
            _mark(mp3, "temoins pub non mesurée " + " ".join(f"{v:.1f}" for v in values))
            continue
        trim_file(mp3, ad - MARGIN)
        _mark(mp3, f"temoins {ad:.2f} coupe auto")
        trimmed += 1
        print(f"{indent}✂ {ad - MARGIN:.1f} s de pub coupées (témoins) : {mp3.name}")
    return trimmed, unresolved


def find_offset(old: Path, new: Path, expected: float, length: float, tolerance: float) -> Optional[float]:
    """Où commence `old` dans `new`, si c'est bien vers `expected` s et que la suite y est décalée
    d'autant jusqu'à la fin (rien d'inséré au milieu). `length` : durée de l'épisode sans pub."""
    offsets = []
    for i, share in enumerate((0, .3, .6, .93)):
        t = 2 + share * (length - 10)
        ref = _features(_decode(old, start=t, duration=REF_SECONDS))
        begin = max(0.0, expected + t - tolerance - 1)
        hay = _decode(new, start=begin, duration=REF_SECONDS + 2 * (tolerance + 1))
        score, pos = _best_match(hay, ref)
        if score >= THRESHOLD:
            offsets.append(begin + pos - t)
        elif i in (0, 3):   # le début et la fin sont indispensables
            return None
    if len(offsets) < 3 or max(offsets) - min(offsets) > 0.5 or abs(offsets[0] - expected) > tolerance:
        return None
    return offsets[0]


def cut_manually(mp3: Path, start: float) -> None:
    """Coupe tout ce qui précède `start` (le début du contenu, repéré à l'écoute)."""
    trim_file(mp3, max(0.0, start - MARGIN))
    _mark(mp3, f"manuel {start:.2f} coupe manuelle")


def mark_no_ad(mp3: Path) -> None:
    """Vérifié à l'écoute : pas de pub. L'épisode n'est plus signalé ni examiné."""
    _mark(mp3, f"{NO_AD}pas de pub")
