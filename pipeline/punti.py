"""Blocchi per la previsione di un punto: stessi byte delle immagini globali, divisi per zona.

Senza, un tocco sulla mappa scaricava circa 120 immagini del mondo (39 MB) per leggere un pixel da ciascuna.
Ogni blocco e' un PNG grigio: una colonna per cella (lato x lato), una riga per (passo, livello.canale).
Uso: python pipeline/punti.py out/
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys

import imagecodecs
import numpy as np

LIVELLI = {"t2m": "RA", "gust": "RA", "precip_rate": "RA", "wind10m": "RGA"}


def rgba(path: Path, forma: tuple[int, int]) -> np.ndarray:
    """Come il canvas del browser: grigio su R, G e B; alfa 255 se assente."""
    a = imagecodecs.png_decode(path.read_bytes())
    if a.ndim == 2:
        a = a[:, :, None]
    if a.dtype != np.uint8 or a.shape[:2] != forma:
        raise ValueError(f"{path}: immagine non coerente con la griglia")
    canali = a.shape[2]
    alfa = a[:, :, -1:] if canali in (2, 4) else np.full((*forma, 1), 255, np.uint8)
    colore = a[:, :, :3] if canali >= 3 else np.repeat(a[:, :, :1], 3, axis=2)
    return np.concatenate([colore, alfa], axis=2)


def scrivi(out: Path, cartella: str, griglia: dict, lato: int, immagini: list[tuple[Path | None, str]]) -> dict:
    forma = (griglia["height"], griglia["width"])
    piani = []
    for path, canali in immagini:
        a = rgba(path, forma) if path else np.zeros((*forma, 4), np.uint8)
        piani += [a[:, :, "RGBA".index(c)] for c in canali]
    cubo = np.stack(piani)
    righe, colonne = -(-forma[0] // lato), -(-forma[1] // lato)
    cubo = np.pad(cubo, ((0, 0), (0, righe * lato - forma[0]), (0, colonne * lato - forma[1])))
    destinazione = out / cartella
    destinazione.mkdir(parents=True)

    def blocco(yx: tuple[int, int]) -> None:
        y, x = yx
        parte = cubo[:, y * lato:(y + 1) * lato, x * lato:(x + 1) * lato].reshape(len(piani), lato * lato)
        (destinazione / f"{y}_{x}.png").write_bytes(imagecodecs.png_encode(np.ascontiguousarray(parte), level=6))

    with ThreadPoolExecutor() as esecutore:
        list(esecutore.map(blocco, [(y, x) for y in range(righe) for x in range(colonne)]))
    return {"url": cartella + "/", "lato": lato}


def costruisci(out: Path) -> dict:
    path = out / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    shutil.rmtree(out / "punti", ignore_errors=True)
    righe = [f"{nome}.{c}" for nome, canali in LIVELLI.items() for c in canali]
    immagini = [(out / passo["layers"][nome]["url"] if nome in passo["layers"] else None, canali)
                for passo in manifest["steps"] for nome, canali in LIVELLI.items()]
    punti = {"ecmwf": {**scrivi(out, "punti/ecmwf", manifest["grid"], 20, immagini), "righe": righe}}
    eu = manifest.get("precip_eu")
    if eu and eu.get("steps"):
        immagini = [(out / passo["url"], "RA") for passo in eu["steps"]]
        punti["precip_eu"] = {**scrivi(out, "punti/precip_eu", eu["grid"], 40, immagini),
                              "righe": ["precip_eu.R", "precip_eu.A"]}
    manifest["punti"] = punti
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return punti


if __name__ == "__main__":
    print(costruisci(Path(sys.argv[1])))
