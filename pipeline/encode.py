"""Quantizzazione dei campi e scrittura PNG."""

from __future__ import annotations

from pathlib import Path

import imagecodecs
import numpy as np


def quantize(field: np.ndarray) -> tuple[np.ndarray, dict[str, float]]:
    values = np.asarray(field, dtype=np.float64)
    finite = np.isfinite(values)
    if not finite.any():
        raise ValueError("campo privo di valori finiti")
    minimum = float(values[finite].min())
    maximum = float(values[finite].max())
    step = (maximum - minimum) / 255.0
    if step == 0.0:
        encoded = np.zeros(values.shape, dtype=np.uint8)
    else:
        safe_values = np.where(finite, values, minimum)
        encoded = np.rint((safe_values - minimum) / step).clip(0, 255).astype(np.uint8)
    encoded[~finite] = 0
    return encoded, {
        "min": minimum,
        "max": maximum,
        "quantization_step": step,
    }


def dequantize(encoded: np.ndarray, minimum: float, maximum: float) -> np.ndarray:
    step = (maximum - minimum) / 255.0
    return minimum + np.asarray(encoded, dtype=np.float64) * step


def write_png(path: str | Path, pixels: np.ndarray) -> None:
    array = np.ascontiguousarray(pixels, dtype=np.uint8)
    if not (array.ndim == 2 or (array.ndim == 3 and array.shape[2] == 4)):
        raise ValueError("il PNG deve essere grayscale (H,W) o RGBA (H,W,4)")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # I filtri di riga tolgono circa il 40% al vento: e' il file piu' pesante all'avvio dell'app.
    destination.write_bytes(imagecodecs.png_encode(array, level=9))


def read_png(path: str | Path) -> np.ndarray:
    """Legge i PNG prodotti da :func:`write_png` (utile per verifica)."""
    return imagecodecs.png_decode(Path(path).read_bytes())


def encode_scalar(field: np.ndarray, path: str | Path) -> dict:
    pixels, metadata = quantize(field)
    write_png(path, pixels)
    return {"encoding": "grayscale8", **metadata}


def encode_precip_rate(field: np.ndarray, path: str | Path) -> dict:
    """Codifica sqrt(mm/h) con zero esatto anche nei campi interamente piovosi."""
    values = np.asarray(field, dtype=np.float64)
    finite = np.isfinite(values)
    if not finite.any():
        raise ValueError("campo privo di valori finiti")
    transformed = np.sqrt(np.maximum(0.0, values[finite]))
    maximum = float(transformed.max())
    step = maximum / 255.0
    pixels = np.zeros(values.shape, dtype=np.uint8)
    if step > 0.0:
        pixels[finite] = np.rint(transformed / step).clip(0, 255).astype(np.uint8)
    write_png(path, pixels)
    return {
        "encoding": "grayscale8", "transform": "sqrt",
        "min": 0.0, "max": maximum, "quantization_step": step,
    }


def encode_masked_scalar(field: np.ndarray, path: str | Path) -> dict:
    """Valore nel rosso, alpha nullo per i punti assenti nel GRIB (terra per swh)."""
    red, metadata = quantize(field)
    rgba = np.zeros((*red.shape, 4), dtype=np.uint8)
    rgba[..., 0] = red
    rgba[..., 3] = np.where(np.isfinite(field), 255, 0)
    write_png(path, rgba)
    return {"encoding": "rgba8", "channels": {"value": "R", "mask": "A"}, **metadata}


def encode_wind(u: np.ndarray, v: np.ndarray, path: str | Path) -> dict:
    if np.shape(u) != np.shape(v):
        raise ValueError("u e v devono avere la stessa griglia")
    red, u_metadata = quantize(u)
    green, v_metadata = quantize(v)
    rgba = np.zeros((*red.shape, 4), dtype=np.uint8)
    rgba[..., 0] = red
    rgba[..., 1] = green
    rgba[..., 3] = np.where(np.isfinite(u) & np.isfinite(v), 255, 0)
    write_png(path, rgba)
    return {
        "encoding": "rgba8",
        "channels": {"u": "R", "v": "G", "mask": "A"},
        "min": [u_metadata["min"], v_metadata["min"]],
        "max": [u_metadata["max"], v_metadata["max"]],
        "quantization_step": [
            u_metadata["quantization_step"],
            v_metadata["quantization_step"],
        ],
    }
