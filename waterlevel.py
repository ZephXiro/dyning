"""Vattenstånd från DMI:s stormflodsmodell DKSS (dkss_nsbs).

Varje DKSS-fil (en per prognostimme) innehåller vattenstånd, strömmar,
temperatur, salthalt och is på många djup – ca 9 MB. Vattenståndet är det
första GRIB-meddelandet (DMI:s parameter 82 vid ytan), så vi hämtar bara
början av filen med en HTTP Range-förfrågan (~70 kB).

DKSS-rutnätet ligger en halv ruta förskjutet mot WAM, så värdena
interpoleras bilinjärt till WAM-rutnätet (land hoppas över).
"""
import concurrent.futures as cf
import datetime as dt
import time
import urllib.request

import eccodes
import numpy as np

import fetch

API = "https://opendataapi.dmi.dk/v1/forecastdata/collections/dkss_nsbs/items"
EXPECTED_STEPS = 121  # 0..120 h
PARAM = 82            # vattenstånd (m) i DMI:s lokala tabell 128

# uint8: värde = q * SCALE + OFFSET, 0..254, 255 = saknas  (−2,54 … +2,54 m i steg om 2 cm)
SCALE, OFFSET = 0.02, -2.54
META = {"scale": SCALE, "offset": OFFSET, "label": "Vattenstånd (m)", "dir": False}


def items_for_run(run):
    return fetch.get_json(f"{API}?modelRun={run:%Y-%m-%dT%H:%M:%SZ}&limit=500")["features"]


def run_items(run, need=EXPECTED_STEPS):
    """Filerna för en DKSS-körning, sorterade, eller None om den inte är komplett."""
    try:
        feats = items_for_run(run)
    except Exception as e:  # noqa: BLE001
        print(f"  DKSS {run:%Y-%m-%d %HZ}: {e}")
        return None
    if len(feats) < need:
        return None
    return sorted(feats, key=lambda x: x["properties"]["datetime"])


def latest_run_not_after(t, back=8):
    """Senaste kompletta DKSS-körning som startar senast t."""
    run = t.replace(minute=0, second=0, microsecond=0, hour=t.hour // 6 * 6)
    for _ in range(back):
        feats = run_items(run)
        if feats:
            return run, feats
        run -= dt.timedelta(hours=6)
    return None, None


def _get_range(url, start, end, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def _first_field(url):
    """Hämtar och avkodar vattenståndet (första meddelandet) ur en DKSS-fil."""
    head = _get_range(url, 0, 131071)
    assert head[:4] == b"GRIB", "inte en GRIB-fil"
    n = int.from_bytes(head[4:7], "big")  # GRIB1: total längd på meddelandet
    msg = head[:n] if n <= len(head) else _get_range(url, 0, n - 1)
    h = eccodes.codes_new_from_message(msg)
    try:
        par = eccodes.codes_get(h, "indicatorOfParameter")
        lev = eccodes.codes_get(h, "indicatorOfTypeOfLevel")
        if par != PARAM or lev != "sfc":
            raise RuntimeError(f"första meddelandet är param {par}/{lev}, inte vattenstånd")
        g = {k: eccodes.codes_get(h, k) for k in (
            "Ni", "Nj", "latitudeOfFirstGridPointInDegrees", "longitudeOfFirstGridPointInDegrees",
            "latitudeOfLastGridPointInDegrees", "longitudeOfLastGridPointInDegrees", "missingValue")}
        v = eccodes.codes_get_values(h).reshape(g["Nj"], g["Ni"]).astype(np.float32)
        v[v == g["missingValue"]] = np.nan
    finally:
        eccodes.codes_release(h)
    return g, v


def _regrid(g, v, grid):
    """Bilinjär interpolation från DKSS-rutnätet till WAM-utsnittet (NaN = land hoppas över)."""
    lat0, lon0 = g["latitudeOfFirstGridPointInDegrees"], g["longitudeOfFirstGridPointInDegrees"]
    dlat = (lat0 - g["latitudeOfLastGridPointInDegrees"]) / (g["Nj"] - 1)
    dlon = (g["longitudeOfLastGridPointInDegrees"] - lon0) / (g["Ni"] - 1)
    lats = grid["lat0"] - np.arange(grid["nj"]) * grid["dlat"]
    lons = grid["lon0"] + np.arange(grid["ni"]) * grid["dlon"]
    fj = (lat0 - lats) / dlat
    fi = (lons - lon0) / dlon
    j0 = np.clip(np.floor(fj).astype(int), 0, g["Nj"] - 2)
    i0 = np.clip(np.floor(fi).astype(int), 0, g["Ni"] - 2)
    ty = np.clip(fj - j0, 0, 1)[:, None]
    tx = np.clip(fi - i0, 0, 1)[None, :]
    J0, I0 = np.meshgrid(j0, i0, indexing="ij")
    num = np.zeros((grid["nj"], grid["ni"]), np.float64)
    den = np.zeros_like(num)
    for dj, di, w in ((0, 0, (1 - ty) * (1 - tx)), (0, 1, (1 - ty) * tx),
                      (1, 0, ty * (1 - tx)), (1, 1, ty * tx)):
        val = v[J0 + dj, I0 + di]
        ok = ~np.isnan(val)
        num += np.where(ok, val, 0) * w
        den += ok * w
    out = np.full(num.shape, np.nan, np.float32)
    good = den > 0.2
    out[good] = (num[good] / den[good]).astype(np.float32)
    return out


def load(feats, grid, workers=8):
    """{giltig tid (iso): 2D float32 på WAM-rutnätet} för de givna DKSS-filerna."""
    def one(x):
        g, v = _first_field(x["asset"]["data"]["href"])
        return x["properties"]["datetime"], _regrid(g, v, grid)
    print(f"  vattenstånd: hämtar {len(feats)} fält …")
    with cf.ThreadPoolExecutor(workers) as ex:
        return dict(ex.map(one, feats))


def quantize(a):
    q = np.full(a.shape, 255, dtype=np.uint8)
    ok = ~np.isnan(a)
    q[ok] = np.clip(np.round((a[ok] - OFFSET) / SCALE), 0, 254).astype(np.uint8)
    return q


def cube_for_times(times, grid, run=None, workers=8):
    """uint8-kub [tid][rad][kolumn] för WAM-tiderna. run = önskad DKSS-körning (annars
    senaste som startar senast första tiden). Tider utan DKSS-data blir 255."""
    t0 = dt.datetime.strptime(times[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    feats = run_items(run) if run else None
    if not feats:
        run, feats = latest_run_not_after(t0)
    out = np.full((len(times), grid["nj"], grid["ni"]), 255, np.uint8)
    if not feats:
        print("  vattenstånd: ingen DKSS-körning hittades")
        return out, None
    want = set(times)
    feats = [x for x in feats if x["properties"]["datetime"] in want]
    fields = load(feats, grid, workers)
    idx = {t: k for k, t in enumerate(times)}
    for t, a in fields.items():
        out[idx[t]] = quantize(a)
    print(f"  vattenstånd: DKSS {run:%Y-%m-%d %HZ}, {len(fields)} av {len(times)} tider")
    return out, run
