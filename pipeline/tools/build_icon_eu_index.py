"""Genera l'indice ICON-EU da CLAT e CLON locali, con SciPy in sviluppo."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.spatial import cKDTree

from pipeline.grib2 import UnstructuredGrid, decode
from pipeline.source_dwd import ICON_EU_GRID, NN_INDEX_PATH


def read_coordinates(clat: Path, clon: Path):
    fields = [decode(path.read_bytes()) for path in (clat, clon)]
    if any(len(messages) != 1 for messages in fields):
        raise ValueError("atteso un solo messaggio GRIB2 per ciascun file CLAT e CLON")
    lat, lon = (messages[0] for messages in fields)
    if not isinstance(lat.grid, UnstructuredGrid) or lat.grid != lon.grid:
        raise ValueError(f"griglie CLAT e CLON incompatibili: {lat.grid}, {lon.grid}")
    if (lat.parameter, lon.parameter) != ("0.191.1", "0.191.2"):
        raise ValueError(f"attesi CLAT e CLON, osservati {lat.parameter}, {lon.parameter}")
    if (not np.isfinite(lat.values).all() or not np.isfinite(lon.values).all()
            or np.any(np.abs(lat.values) > 90) or np.any((lon.values < -180) | (lon.values > 360))):
        raise ValueError("coordinate CLAT/CLON mancanti o fuori intervallo in gradi")
    return lat.values, lon.values, lat.grid


def unit_xyz(lat, lon):
    phi, lam = np.deg2rad(lat), np.deg2rad(lon)
    return np.stack((np.cos(phi) * np.cos(lam), np.cos(phi) * np.sin(lam), np.sin(phi)), axis=-1)


def build_index(clat: Path, clon: Path, output: Path):
    lat, lon, native_grid = read_coordinates(clat, clon)
    target = ICON_EU_GRID
    # Scansione 64: la prima riga è quella meridionale; 336.5° E equivale a -23.5°.
    target_lon, target_lat = np.meshgrid(target.lon1 + np.arange(target.ni) * target.di,
                                         target.lat1 + np.arange(target.nj) * target.dj)
    # La corda sulla sfera unitaria cresce con la distanza lungo il cerchio massimo.
    distances, indices = cKDTree(unit_xyz(lat, lon)).query(unit_xyz(target_lat, target_lon))
    with TemporaryDirectory(prefix=".icon-eu-", dir=output.parent) as directory:
        candidate = Path(directory) / output.name
        with candidate.open("wb") as archive:
            np.savez_compressed(
                archive,
                indices=indices.astype(np.int32),
                native_grid=json.dumps(asdict(native_grid) | {"uuid": native_grid.uuid.hex}, sort_keys=True),
                target_grid=json.dumps(asdict(target), sort_keys=True),
            )
        candidate.replace(output)
    km = 2 * 6371.0 * np.arcsin(np.minimum(distances / 2, 1))
    print(f"{output}: {indices.size} celle, distanza mediana {np.median(km):.3f} km, "
          f"massima {km.max():.3f} km, {native_grid}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clat", type=Path)
    parser.add_argument("clon", type=Path)
    parser.add_argument("--output", type=Path, default=NN_INDEX_PATH)
    args = parser.parse_args()
    build_index(args.clat, args.clon, args.output)
