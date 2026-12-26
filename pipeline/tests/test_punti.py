import json

import imagecodecs
import numpy as np

from pipeline.punti import costruisci


def test_blocchi_uguali_alle_immagini(tmp_path):
    caso = np.random.default_rng(1)
    vento = caso.integers(0, 256, (45, 70, 4), np.uint8)
    temp = caso.integers(0, 256, (45, 70), np.uint8)
    eu = caso.integers(0, 256, (50, 90, 2), np.uint8)
    for nome, a in (("w.png", vento), ("t.png", temp), ("e.png", eu)):
        (tmp_path / nome).write_bytes(imagecodecs.png_encode(a))
    (tmp_path / "manifest.json").write_text(json.dumps({
        "grid": {"width": 70, "height": 45},
        "steps": [{"layers": {"t2m": {"url": "t.png"}}}, {"layers": {"wind10m": {"url": "w.png"}}}],
        "precip_eu": {"grid": {"width": 90, "height": 50}, "steps": [{"url": "e.png"}]}}))
    punti = costruisci(tmp_path)
    assert json.loads((tmp_path / "manifest.json").read_text())["punti"] == punti

    def leggi(fonte, passo, riga, y, x):
        p = punti[fonte]
        lato, righe = p["lato"], p["righe"]
        a = imagecodecs.png_decode((tmp_path / p["url"] / f"{y // lato}_{x // lato}.png").read_bytes())
        return a[passo * len(righe) + righe.index(riga), y % lato * lato + x % lato]

    for y, x in ((0, 0), (44, 69), (21, 39)):
        assert leggi("ecmwf", 0, "t2m.R", y, x) == temp[y, x]
        assert leggi("ecmwf", 0, "t2m.A", y, x) == 255
        assert leggi("ecmwf", 1, "t2m.A", y, x) == 0  # livello assente nel passo
        assert [leggi("ecmwf", 1, "wind10m." + c, y, x) for c in "RGA"] == list(vento[y, x, [0, 1, 3]])
    assert [leggi("precip_eu", 0, "precip_eu." + c, 49, 89) for c in "RA"] == list(eu[49, 89])
