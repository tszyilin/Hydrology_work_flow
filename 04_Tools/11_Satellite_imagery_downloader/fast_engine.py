# -*- coding: utf-8 -*-
"""
FAST ENGINE — standalone (no QGIS) bulk downloader built on top of
the "Landsat Download" plugin's engine.py. Sources: Landsat
(Planetary Computer), Sentinel-2 raw bands (Earth Search, or
Copernicus Data Space with a login) — see SOURCES.

What it adds over the plugin:
  - band-level parallelism (many band files at once, not 1-4 scenes)
  - one SAS token per storage container (cached ~1 h) instead of one
    signing request per band -> no 429 rate-limit errors when many
    downloads run in parallel
  - pooled HTTP connections, retries with back-off, clean Stop
  - product building (memory heavy) limited by its own semaphore so
    many downloads never mean many 1 GB numpy arrays at once
  - searching split into yearly chunks (2001 / 2002 / 2003 ...),
    each year written to its own sub-folder, resumable
  - events go to a queue the GUI polls -> no signal flood
"""

import os
import sys
import time
import queue
import calendar
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urljoin

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "Landsat-Download"))

# Anaconda's GDAL does not always know where its data folder is
if "GDAL_DATA" not in os.environ:
    _gdal_data = os.path.join(sys.prefix, "Library", "share", "gdal")
    if os.path.isdir(_gdal_data):
        os.environ["GDAL_DATA"] = _gdal_data

import re                                         # noqa: E402
import numpy as np                                # noqa: E402
import requests                                   # noqa: E402
from requests.adapters import HTTPAdapter         # noqa: E402
from osgeo import gdal                            # noqa: E402

import engine                                     # noqa: E402

TOKEN_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
CDSE_TOKEN_URL = ("https://identity.dataspace.copernicus.eu/auth/realms/"
                  "CDSE/protocol/openid-connect/token")
M2M_URL = "https://m2m.cr.usgs.gov/api/api/json/stable/"
# USGS M2M dataset of each Landsat Level-1 platform (STAC "LANDSAT_8")
M2M_DATASETS = {"landsat_4": "landsat_tm_c2_l1",
                "landsat_5": "landsat_tm_c2_l1",
                "landsat_7": "landsat_etm_c2_l1",
                "landsat_8": "landsat_ot_c2_l1",
                "landsat_9": "landsat_ot_c2_l1"}
RETRIES = 5
CHUNK = 1024 * 1024

PLATFORMS = [("Landsat 4", "landsat-4"), ("Landsat 5", "landsat-5"),
             ("Landsat 7", "landsat-7"), ("Landsat 8", "landsat-8"),
             ("Landsat 9", "landsat-9")]
S2_PLATFORMS = [("Sentinel-2A", "sentinel-2a"),
                ("Sentinel-2B", "sentinel-2b"),
                ("Sentinel-2C", "sentinel-2c")]
# USGS STAC writes "LANDSAT_8"; compared in lower case
L1_PLATFORMS = [(label, value.replace("-", "_"))
                for label, value in PLATFORMS]

# extra raw bands that can be downloaded on top of the products
# (Landsat names; each source maps them to its own asset, None = the
# source does not have it -> the GUI greys the box out)
EXTRA_BANDS = {"qa_pixel": "QA_PIXEL (cloud / shadow mask)",
               "pan": "B8 panchromatic (15 m, Landsat 7-9)"}

# =============================================================================
#  SOURCES — where scenes come from. Band names everywhere else are the
#  Landsat asset names of engine.PRODUCTS; "asset_map" translates them
#  to the source's own asset (None = the source has no such band).
# =============================================================================

SOURCES = {
    "landsat": {
        "label": "Landsat C2 L2 (Planetary Computer)",
        "stac_url": engine.STAC_URL, "collection": engine.COLLECTION,
        "platforms": PLATFORMS, "default_platforms": ["landsat-5",
                                                      "landsat-7"],
        "platform_filter": True, "signed": True, "auth": None,
        "https_alternate": False, "ext": ".tif",
        "asset_map": {"pan": None},     # Level-2 has no B8
        # folder "" = straight into the output folder, as before, so
        # downloads already started there still resume
        "products": True, "max_connections": None, "folder": "",
        "gb_per_band": engine.GB_PER_BAND,
        "extra_label": "QA_PIXEL (cloud / shadow mask)",
        "hint": "2001-2003: Landsat 5 + 7. Landsat 7 has scan-line gaps "
                "(SLC-off) after 31 May 2003."},
    "landsat_l1": {
        "label": "Landsat C2 Level-1 (USGS — login, has B8 pan)",
        "stac_url": "https://landsatlook.usgs.gov/stac-server/search",
        "collection": "landsat-c2l1",
        "platforms": L1_PLATFORMS,
        "default_platforms": ["landsat_7", "landsat_8", "landsat_9"],
        "platform_filter": False,          # values are "LANDSAT_8"
        "signed": False, "auth": "usgs",
        "https_alternate": False, "ext": ".TIF",
        "asset_map": {"lwir11": None, "lwir": None},
        "products": False, "max_connections": 8,
        "folder": "Landsat_L1", "gb_per_band": 0.08,
        "extra_label": "QA_PIXEL (cloud / shadow mask)",
        "hint": "Top-of-atmosphere Level-1 bands (not surface "
                "reflectance), incl. B8 panchromatic 15 m (Landsat 7-9). "
                "Needs a USGS account with M2M access + an application "
                "token."},
    "s2_earthsearch": {
        "label": "Sentinel-2 L2A (Earth Search, AWS — fast, no login)",
        "stac_url": "https://earth-search.aws.element84.com/v1/search",
        "collection": "sentinel-2-c1-l2a",
        "platforms": S2_PLATFORMS,
        "default_platforms": [p for _, p in S2_PLATFORMS],
        "platform_filter": True, "signed": False, "auth": None,
        "https_alternate": False, "ext": ".tif",
        "asset_map": {"nir08": "nir", "qa_pixel": "scl",
                      "lwir11": None, "lwir": None,
                      "pan": None},
        "products": False, "max_connections": None, "folder": "Sentinel2",
        "gb_per_band": 0.18,
        "extra_label": "SCL (scene classification / cloud mask)",
        "hint": "Sentinel-2 starts mid-2015. Raw bands at native "
                "resolution (10 m: blue, green, red, nir; 20 m: swir). "
                "Older years are still being added — if few scenes "
                "are found, use the 'all years' source."},
    "s2_earthsearch_old": {
        "label": "Sentinel-2 L2A (Earth Search, all years — no login)",
        "stac_url": "https://earth-search.aws.element84.com/v1/search",
        "collection": "sentinel-2-l2a",
        "platforms": S2_PLATFORMS,
        "default_platforms": [p for _, p in S2_PLATFORMS],
        "platform_filter": True, "signed": False, "auth": None,
        "https_alternate": False, "ext": ".tif",
        "asset_map": {"nir08": "nir", "qa_pixel": "scl",
                      "lwir11": None, "lwir": None,
                      "pan": None},
        # same scene often listed twice (_0_ / _1_ = re-processed);
        # bands with a +1000 offset get it removed after download
        "dedupe": True, "fix_offset": True,
        "products": False, "max_connections": None,
        "folder": "Sentinel2_AllYears", "gb_per_band": 0.18,
        "extra_label": "SCL (scene classification / cloud mask)",
        "hint": "Older Earth Search collection — complete archive, no "
                "login. From Jan 2022 ESA adds +1000 to band values; "
                "the downloader subtracts it, so all years match."},
    "s2_cdse": {
        "label": "Sentinel-2 L2A (Copernicus Data Space — login)",
        "stac_url": "https://stac.dataspace.copernicus.eu/v1/search",
        "collection": "sentinel-2-l2a",
        "platforms": S2_PLATFORMS,
        "default_platforms": [p for _, p in S2_PLATFORMS],
        "platform_filter": False,          # CDSE rejects "in" queries
        "signed": False, "auth": "cdse",
        "https_alternate": True, "ext": ".jp2",
        "asset_map": {"blue": "B02_10m", "green": "B03_10m",
                      "red": "B04_10m", "nir08": "B08_10m",
                      "swir16": "B11_20m", "swir22": "B12_20m",
                      "qa_pixel": "SCL_20m", "lwir11": None, "lwir": None,
                      "pan": None},
        "products": False, "max_connections": 4,   # CDSE per-user limit
        "folder": "Sentinel2_CDSE", "gb_per_band": 0.12,
        "extra_label": "SCL (scene classification / cloud mask)",
        "hint": "Free Copernicus account needed. Max 4 downloads at once "
                "and servers in Europe — slower than Earth Search."},
}


def source_assets(source, item, product_keys, extra_bands=()):
    """The source's asset names needed for the products + extras."""
    names = engine.needed_assets(item, {p: True for p in product_keys})
    names += [b for b in extra_bands if b not in names]
    assets = []
    for name in names:
        asset = source["asset_map"].get(name, name)
        if asset and asset in item["assets"] and asset not in assets:
            assets.append(asset)
    return assets


def asset_href(source, item, asset):
    entry = item["assets"][asset]
    if source["https_alternate"]:
        return entry["alternate"]["https"]["href"]
    return entry["href"]


def preview_href(item):
    """URL of the scene's small quick-look image (PNG / JPEG), or None.
    Planetary Computer: "rendered_preview"; Earth Search / CDSE:
    "thumbnail" (CDSE keeps the https link under "alternate")."""
    for name in ("rendered_preview", "thumbnail"):
        entry = item["assets"].get(name)
        if entry is None:
            continue
        href = entry["href"]
        if not href.startswith("http"):
            href = entry.get("alternate", {}).get("https", {}).get("href")
        if href:
            return href
    return None


def scene_grid(item):
    """(epsg, west, north, width, height) in metres of the scene's raster
    grid — the quick-look covers exactly this extent. From the item's
    proj:* fields (Landsat) or the first band that has them (S2).
    None if the item does not say."""
    for entry in [item["properties"]] + list(item["assets"].values()):
        transform, shape = entry.get("proj:transform"), entry.get(
            "proj:shape")
        if not transform or not shape:
            continue
        epsg = entry.get("proj:epsg") or item["properties"].get(
            "proj:epsg")
        code = entry.get("proj:code") or item["properties"].get(
            "proj:code")
        if not epsg and code and code.upper().startswith("EPSG:"):
            epsg = int(code.split(":")[1])
        if not epsg:
            continue
        rows, columns = shape
        return (int(epsg), transform[2], transform[5],
                columns * transform[0], rows * -transform[4])
    return None


def fetch_preview(item, session=None):
    """Bytes of the quick-look image (raises if there is none)."""
    href = preview_href(item)
    if href is None:
        raise RuntimeError("this scene has no preview image")
    response = (session or requests).get(href, timeout=60)
    if response.status_code != 200:
        raise RuntimeError(f"preview failed (code {response.status_code})")
    return response.content


class Cancelled(Exception):
    pass


def make_session(pool_size):
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size,
                          pool_maxsize=pool_size)
    session.mount("https://", adapter)
    return session


# =============================================================================
#  SEARCH — split into yearly chunks
# =============================================================================

def year_chunks(date_from, date_to, split):
    """[('2001', '2001-01-01', '2001-12-31'), ...] or one chunk."""
    if not split:
        return [(f"{date_from}_{date_to}", date_from, date_to)]
    chunks = []
    for year in range(int(date_from[:4]), int(date_to[:4]) + 1):
        start = max(date_from, f"{year}-01-01")
        end = min(date_to, f"{year}-12-31")
        chunks.append((str(year), start, end))
    return chunks


def search_stac(source, aoi, date_from, date_to, clouds, platforms):
    """STAC search with paging (same idea as engine.search_scenes, but
    for any source; follows POST-body and GET 'next' links)."""
    query = {"eo:cloud_cover": {"lte": clouds}}
    if source["platform_filter"]:
        query["platform"] = {"in": platforms}
    body = {"collections": [source["collection"]], "intersects": aoi,
            "datetime": f"{date_from}T00:00:00Z/{date_to}T23:59:59Z",
            "query": query, "limit": 100}
    url, method, items = source["stac_url"], "POST", []
    while True:
        if method == "POST":
            response = requests.post(url, json=body, timeout=90)
        else:
            response = requests.get(url, timeout=90)
        if response.status_code != 200:
            raise RuntimeError(f"search failed: {response.text[:200]}")
        payload = response.json()
        items.extend(payload.get("features", []))
        link = next((l for l in payload.get("links", [])
                     if l.get("rel") == "next"), None)
        if not link:
            break
        url = link.get("href", url)
        method = link.get("method", "GET").upper()
        if method == "POST":
            body = dict(body, **link["body"]) if link.get("merge") \
                else link.get("body", body)
    # platform filter on our side too (needed where the server can't)
    items = [item for item in items
             if engine.scene_platform(item).lower() in platforms]
    return newest_versions(items) if source.get("dedupe") else items


def newest_versions(items):
    """Old Earth Search lists a re-processed scene next to the original
    (S2A_52KDA_20220320_0_L2A / ..._1_L2A): keep the newest baseline."""
    best = {}
    for item in items:
        key = re.sub(r"_\d+_L2A$", "", item["id"])
        rank = (item["properties"].get("s2:processing_baseline", ""),
                item["id"])
        if key not in best or rank > best[key][0]:
            best[key] = (rank, item)
    return [item for _, item in best.values()]


def band_offset(item, asset):
    """The asset's stored offset (raster:bands), e.g. -0.1 = values
    carry +1000 (ESA processing baseline 04.00+, from 25 Jan 2022)."""
    bands = item["assets"][asset].get("raster:bands") or [{}]
    return bands[0].get("offset") or 0


def remove_offset(source_path, target, scale_offset):
    """Writes source_path minus the offset (in raw values: -0.1 / 0.0001
    = 1000) to target. Nodata 0 stays 0; valid pixels never drop below
    1, so they are not mistaken for nodata. Row blocks keep RAM small."""
    shift = int(round(-scale_offset / 0.0001))
    src = gdal.Open(source_path)
    band = src.GetRasterBand(1)
    temp_path = target + ".fix.tif"
    out = gdal.GetDriverByName("GTiff").Create(
        temp_path, src.RasterXSize, src.RasterYSize, 1, gdal.GDT_UInt16,
        options=["COMPRESS=DEFLATE", "PREDICTOR=2", "TILED=YES",
                 "BIGTIFF=IF_SAFER"])
    out.SetGeoTransform(src.GetGeoTransform())
    out.SetProjection(src.GetProjection())
    out_band = out.GetRasterBand(1)
    out_band.SetNoDataValue(0)
    for y in range(0, src.RasterYSize, 1024):
        rows = min(1024, src.RasterYSize - y)
        data = band.ReadAsArray(0, y, src.RasterXSize, rows).astype(
            np.int32)
        fixed = np.where(data == 0, 0, np.maximum(data - shift, 1))
        out_band.WriteArray(fixed.astype(np.uint16), 0, y)
    out_band.FlushCache()
    out = src = None                   # close both files
    os.replace(temp_path, target)


def search_chunks(source, aoi, date_from, date_to, clouds, platforms,
                  split, log=print, stop=None):
    """Searches every chunk (with retries). Returns
    [(label, [items])] — scenes de-duplicated across chunks."""
    results, seen = [], set()
    for label, start, end in year_chunks(date_from, date_to, split):
        if stop is not None and stop.is_set():
            raise Cancelled()
        log(f"Searching {label} ({start} .. {end})...")
        for attempt in range(1, RETRIES + 1):
            try:
                items = search_stac(source, aoi, start, end, clouds,
                                    platforms)
                break
            except Exception as error:
                log(f"  search {label} attempt {attempt} failed: {error}")
                if attempt == RETRIES:
                    raise
                time.sleep(5 * attempt)
        items = [item for item in items if item["id"] not in seen]
        seen.update(item["id"] for item in items)
        items.sort(key=engine.scene_date)
        log(f"  {label}: {len(items)} scenes")
        results.append((label, items))
    return results


# =============================================================================
#  SIGNING — one cached SAS token per storage container
# =============================================================================

class Signer:
    def __init__(self, session):
        self.session = session
        self.lock = threading.Lock()
        self.tokens = {}            # (account, container) -> (token, expiry)

    @staticmethod
    def _key(href):
        # https://<account>.blob.core.windows.net/<container>/...
        host, path = href.split("://", 1)[1].split("/", 1)
        return host.split(".")[0], path.split("/", 1)[0]

    def _fetch(self, key):
        for attempt in range(1, RETRIES + 1):
            response = self.session.get(f"{TOKEN_URL}/{key[0]}/{key[1]}",
                                        timeout=30)
            if response.status_code == 200:
                data = response.json()
                expiry = calendar.timegm(time.strptime(
                    data["msft:expiry"][:19], "%Y-%m-%dT%H:%M:%S"))
                return data["token"], expiry
            time.sleep(3 * attempt)
        raise RuntimeError(f"token request failed "
                           f"(code {response.status_code})")

    def sign(self, href, refresh=False):
        key = self._key(href)
        with self.lock:
            token, expiry = self.tokens.get(key, (None, 0))
            if refresh or token is None or time.time() > expiry - 300:
                token, expiry = self._fetch(key)
                self.tokens[key] = (token, expiry)
        return f"{href}{'&' if '?' in href else '?'}{token}"


# =============================================================================
#  LOGIN — Copernicus Data Space bearer token (cached, auto-refreshed)
# =============================================================================

class LoginFailed(RuntimeError):
    pass


class TokenAuth:
    """CDSE password login. The token lives ~10 min; it is renewed a
    minute before it expires (or after a 401). The password stays in
    memory only."""

    def __init__(self, session, username, password):
        self.session = session
        self.username = username
        self.password = password
        self.lock = threading.Lock()
        self.token, self.expiry = None, 0

    def _login(self):
        response = self.session.post(CDSE_TOKEN_URL, timeout=30, data={
            "client_id": "cdse-public", "grant_type": "password",
            "username": self.username, "password": self.password})
        if response.status_code in (400, 401):
            raise LoginFailed("Copernicus login failed — check the "
                              "e-mail and password.")
        if response.status_code != 200:
            raise RuntimeError(f"login request failed "
                               f"(code {response.status_code})")
        data = response.json()
        self.token = data["access_token"]
        self.expiry = time.time() + int(data.get("expires_in", 600))

    def headers(self, refresh=False):
        with self.lock:
            if refresh or self.token is None or \
                    time.time() > self.expiry - 60:
                self._login()
            return {"Authorization": f"Bearer {self.token}"}


class UsgsAuth:
    """USGS M2M login (EarthExplorer username + application token —
    not the password). The search runs on the open LandsatLook STAC;
    only the band files come through M2M: download-options lists a
    scene's files, download-request returns a pre-signed URL per file,
    so the download itself needs no header."""

    def __init__(self, session, username, token, stop=None):
        self.session = session
        self.username = username
        self.token = token
        self.stop = stop or threading.Event()
        self.lock = threading.Lock()
        self.api_key = None
        self.files = {}           # scene id -> {FILE NAME: (entity, product)}
        self.urls = {}            # (scene id, asset) -> url

    def _call(self, endpoint, payload, relogin=True):
        headers = {"X-Auth-Token": self.api_key} if self.api_key else {}
        response = self.session.post(M2M_URL + endpoint, json=payload,
                                     headers=headers, timeout=120)
        try:
            body = response.json()
        except ValueError:
            body = {"errorCode": f"HTTP {response.status_code}",
                    "errorMessage": "no JSON answer"}
        code = body.get("errorCode")
        if not code:
            return body.get("data")
        if relogin and endpoint != "login-token" and \
                (code.startswith("AUTH") or code.startswith("HTTP 40")):
            self._login()                     # key expired: once more
            return self._call(endpoint, payload, relogin=False)
        raise RuntimeError(f"USGS {endpoint}: {code} — "
                           f"{body.get('errorMessage', '')}")

    def _login(self):
        self.api_key = None
        try:
            self.api_key = self._call("login-token", {
                "username": self.username, "token": self.token})
        except RuntimeError as error:
            raise LoginFailed(
                f"USGS login failed — check the username and application "
                f"token, and that M2M access is approved ({error})")

    def headers(self, refresh=False):
        """Download URLs are pre-signed; this only checks the login."""
        with self.lock:
            if self.api_key is None:
                self._login()
        return {}

    def _scene_files(self, item):
        platform = engine.scene_platform(item).lower()
        dataset = M2M_DATASETS.get(platform)
        if dataset is None:
            raise RuntimeError(f"no USGS dataset for {platform}")
        products = self._call("download-options", {
            "datasetName": dataset,
            "entityIds": [item["properties"]["landsat:scene_id"]],
            "includeSecondaryFileGroups": True}) or []
        files = {}
        for product in products:
            for entry in [product] + (product.get("secondaryDownloads")
                                      or []):
                if entry.get("available") and entry.get("displayId"):
                    files[entry["displayId"].upper()] = (
                        entry["entityId"], entry["id"])
        return files

    def _file_url(self, entity, product):
        label = f"hydro_{entity}_{product}"
        data = self._call("download-request", {
            "downloads": [{"entityId": entity, "productId": product}],
            "label": label}) or {}
        for entry in data.get("availableDownloads") or []:
            if entry.get("url"):
                return entry["url"]
        for _ in range(60):                   # being prepared: ~10 min
            if self.stop.wait(10):
                raise Cancelled()
            data = self._call("download-retrieve", {"label": label}) or {}
            for entry in data.get("available") or []:
                if entry.get("url"):
                    return entry["url"]
        raise RuntimeError("USGS did not prepare the file within 10 min")

    def band_url(self, item, asset, refresh=False):
        key = (item["id"], asset)
        with self.lock:
            if self.api_key is None:
                self._login()
            if not refresh and key in self.urls:
                return self.urls[key]
            if item["id"] not in self.files:
                self.files[item["id"]] = self._scene_files(item)
            name = item["assets"][asset]["href"].rsplit("/", 1)[1].upper()
            match = self.files[item["id"]].get(name)
            if match is None:
                raise RuntimeError(f"USGS offers no {name} for download")
            self.urls[key] = self._file_url(*match)
            return self.urls[key]


# auth key of a source -> how the GUI asks for it and which class logs in
LOGINS = {
    "cdse": {"title": "Copernicus login:", "user_hint": "e-mail",
             "secret_hint": "password (not saved)",
             "link": ("https://dataspace.copernicus.eu",
                      "Free account: dataspace.copernicus.eu"),
             "missing": "Enter your Copernicus Data Space e-mail and "
                        "password (section 0).",
             "auth": TokenAuth},
    "usgs": {"title": "USGS login:", "user_hint": "username",
             "secret_hint": "application token (not saved)",
             "link": ("https://ers.cr.usgs.gov/profile/access",
                      "M2M access + token: ers.cr.usgs.gov"),
             "missing": "Enter your USGS EarthExplorer username and M2M "
                        "application token (section 0).",
             "auth": UsgsAuth},
}


# =============================================================================
#  DOWNLOADER
# =============================================================================

class BulkDownloader:
    """
    jobs: list of (item, folder, source). Runs in a background thread
    (call run()). Talks to the GUI only through self.events:
      ("log", text) / ("scene", record_dict) / ("done", summary)
    self.bytes_done is read by the GUI to compute the speed.
    """

    def __init__(self, jobs, products, extra_bands=(), raw_only=False,
                 keep_bands=True, workers=8, builders=2):
        self.jobs = jobs
        self.products = {p: True for p, on in products.items() if on}
        self.extra_bands = list(extra_bands)
        self.raw_only = raw_only
        self.keep_bands = keep_bands or raw_only
        self.workers = workers
        self.builders = builders
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.bytes_done = 0
        self._bytes_lock = threading.Lock()
        self.active = {}          # (scene id, band) -> live state dict
        self.session = make_session(workers + 4)
        self.signer = Signer(self.session)
        self.auths = {}           # source "auth" key -> TokenAuth
        self.build_gate = threading.Semaphore(builders)
        # one band pool per source, so a source with a connection cap
        # (CDSE: 4) never blocks the others' slots
        self.band_pools = {}
        # enough scenes in flight (~3+ bands each) to keep every band
        # slot busy while others build products — but not so many that
        # every scene is half-done at once
        self.scene_pool = ThreadPoolExecutor(
            max(2, workers // 3) + builders, thread_name_prefix="scene")
        self._lock = threading.Lock()
        self._pending = {}        # future -> (item, folder)
        self._queued = set()      # (scene id, folder) ever queued
        self.total = 0
        self.closed = False

    def set_login(self, auth_key, username, password):
        auth = LOGINS[auth_key]["auth"](self.session, username, password)
        if hasattr(auth, "stop"):
            auth.stop = self.stop             # Stop also ends its waits
        self.auths[auth_key] = auth

    def band_pool(self, source):
        with self._lock:
            pool = self.band_pools.get(source["label"])
            if pool is None:
                size = min(self.workers,
                           source["max_connections"] or self.workers)
                pool = ThreadPoolExecutor(size, thread_name_prefix="band")
                self.band_pools[source["label"]] = pool
            return pool

    def add_jobs(self, jobs):
        """Adds scenes to the running queue. Returns how many were new,
        or None if this run has already finished (start a new one)."""
        added = 0
        with self._lock:
            if self.closed:
                return None
            for item, folder, source in jobs:
                if (item["id"], folder) in self._queued:
                    continue
                self._queued.add((item["id"], folder))
                self.total += 1
                future = self.scene_pool.submit(self.do_scene, item,
                                                folder, source, self.total)
                self._pending[future] = (item, folder)
                added += 1
        return added

    def log(self, text):
        self.events.put(("log", text))

    # ---- one band ----------------------------------------------------------
    def download_band(self, item, asset, folder, source, who):
        """Downloads one band; while it runs, self.active[(scene,
        band)] holds its live state for the GUI's progress table."""
        key = (item["id"], asset)
        try:
            return self._download_band(item, asset, folder, source, who,
                                       key)
        finally:
            self.active.pop(key, None)

    def _request(self, source, href, headers, refresh):
        """GET with signing / login. Redirects are followed by hand so
        the login header survives a hop to another host."""
        url = self.signer.sign(href, refresh=refresh) if source["signed"] \
            else href
        if source["auth"]:
            auth = self.auths.get(source["auth"])
            if auth is None:
                raise LoginFailed("no login given for this source")
            headers = dict(headers, **auth.headers(refresh=refresh))
        for _ in range(5):
            response = self.session.get(url, stream=True, headers=headers,
                                        timeout=(30, 120),
                                        allow_redirects=False)
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            url = urljoin(url, response.headers["Location"])
            response.close()
        raise RuntimeError("too many redirects")

    def _download_band(self, item, asset, folder, source, who, key):
        """
        A broken connection keeps the .part file and the next attempt
        asks only for the missing bytes (HTTP Range) — also across
        runs, so Stop / crash never wastes data. Attempts that made
        progress do not count towards the limit.
        """
        target = os.path.join(folder, f"{item['id']}_{asset}"
                                      f"{source['ext']}")
        if os.path.exists(target):
            return target
        temp_path = target + ".part"
        resolve = getattr(self.auths.get(source["auth"]), "band_url", None)
        href = None if resolve else asset_href(source, item, asset)
        refresh = False
        failures = 0
        entry = {"scene": item["id"], "asset": asset, "done": 0,
                 "total": 0, "state": "connecting"}
        self.active[key] = entry
        while True:
            if self.stop.is_set():
                raise Cancelled()
            have = os.path.getsize(temp_path) \
                if os.path.exists(temp_path) else 0
            got = 0
            entry["done"] = have
            try:
                if resolve:                   # USGS: URL per file, on demand
                    href = resolve(item, asset, refresh=refresh)
                headers = {"Range": f"bytes={have}-"} if have else {}
                with self._request(source, href, headers,
                                   refresh) as response:
                    code = response.status_code
                    if code in (401, 403):
                        refresh = True
                        raise RuntimeError(f"code {code} (token)")
                    if code == 416:            # .part is already whole
                        return self._finish(item, asset, source,
                                            temp_path, target, entry)
                    if code == 206:
                        mode = "ab"
                        total = int(response.headers.get(
                            "Content-Range", "/0").rsplit("/", 1)[1])
                    elif code == 200:          # server ignored Range
                        mode, have = "wb", 0
                        total = int(response.headers.get(
                            "Content-Length", 0))
                    else:
                        raise RuntimeError(f"code {code}")
                    entry.update(total=total, done=have,
                                 state="downloading")
                    with open(temp_path, mode) as handle:
                        for chunk in response.iter_content(CHUNK):
                            if self.stop.is_set():
                                raise Cancelled()
                            handle.write(chunk)
                            got += len(chunk)
                            entry["done"] = have + got
                            with self._bytes_lock:
                                self.bytes_done += len(chunk)
                if total and have + got < total:
                    raise RuntimeError(f"incomplete ({have + got} of "
                                       f"{total} bytes)")
                return self._finish(item, asset, source, temp_path,
                                    target, entry)
            except (Cancelled, LoginFailed):
                raise                       # keep .part for resuming
            except Exception as error:
                if got == 0:
                    failures += 1
                if failures >= RETRIES:
                    raise RuntimeError(f"band {asset} failed after "
                                       f"{RETRIES} attempts ({error})")
                entry["state"] = f"reconnecting ({failures}/{RETRIES})"
                self.log(f"{who} resume {asset} at "
                         f"{(have + got)/1e6:.0f} MB "
                         f"(fail {failures}/{RETRIES}): "
                         f"{str(error)[:80]}")
                self.stop.wait(min(60, 5 * max(1, failures)))

    def _finish(self, item, asset, source, temp_path, target, entry):
        """Complete .part -> target; removes the +1000 offset first
        where the source asks for it (the target only appears once the
        band is final, so a crash here just repeats the fix)."""
        offset = band_offset(item, asset) if source.get("fix_offset") \
            else 0
        if offset:
            entry["state"] = "removing +1000 offset"
            remove_offset(temp_path, target, offset)
            self._remove(temp_path)
        else:
            os.replace(temp_path, target)
        return target

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except OSError:
            pass

    # ---- one scene ---------------------------------------------------------
    def do_scene(self, item, folder, source, number):
        who = f"[{number}]"
        base = item["id"]
        start = time.time()
        if self.stop.is_set():
            raise Cancelled()
        os.makedirs(folder, exist_ok=True)

        if self.raw_only or not source["products"]:
            todo = []
            assets = source_assets(source, item, self.products,
                                   self.extra_bands)
            missing = [a for a in assets if not os.path.exists(
                os.path.join(folder, f"{base}_{a}{source['ext']}"))]
            if not missing:
                return [], "skipped (already done)", 0
        else:
            todo = [p for p in self.products if not os.path.exists(
                os.path.join(folder, f"{base}_{p}.tif"))]
            if not todo:
                return [], "skipped (already done)", 0
            assets = source_assets(source, item, todo, self.extra_bands)
        if not assets:
            raise RuntimeError("none of the chosen bands exist for this "
                               "scene")

        # all bands of this scene download in parallel in the band pool
        self.events.put(("status", (base, f"downloading {len(assets)} "
                                          f"bands")))
        pool = self.band_pool(source)
        futures = {pool.submit(self.download_band, item, asset, folder,
                               source, who): asset
                   for asset in assets}
        wait(futures)
        band_paths = {}
        for future, asset in futures.items():
            band_paths[asset] = future.result()   # re-raises errors
        if self.stop.is_set():
            raise Cancelled()

        created = []
        if todo:
            with self.build_gate:                 # limit RAM use
                if self.stop.is_set():
                    raise Cancelled()
                self.events.put(("status", (base, "building products")))
                created = engine.make_products(
                    item, band_paths, folder, todo, self.log, who)
            if not self.keep_bands:
                extras = set(source_assets(source, item, [],
                                           self.extra_bands))
                for asset, path in band_paths.items():
                    if asset not in extras:       # QA/SCL is kept
                        self._remove(path)

        elapsed = time.time() - start
        self.log(f"{who} done {base} ({elapsed/60:.1f} min)")
        return created, "OK", elapsed

    # ---- everything --------------------------------------------------------
    def run(self):
        """Works through the queue until it is empty — scenes added
        with add_jobs() meanwhile are picked up as well."""
        counts = {"ok": 0, "failed": 0, "skipped": 0, "cancelled": 0}
        reports = {}              # folder -> rows
        self.add_jobs(self.jobs)
        try:
            while True:
                with self._lock:
                    pending = set(self._pending)
                    if not pending:
                        self.closed = True     # no more add_jobs()
                        break
                finished, _ = wait(pending, timeout=0.5,
                                   return_when="FIRST_COMPLETED")
                for future in finished:
                    with self._lock:
                        item, folder = self._pending.pop(future)
                    created, seconds = [], 0
                    try:
                        created, status, seconds = future.result()
                        key = "skipped" if status.startswith("skipped") \
                            else "ok"
                    except Cancelled:
                        status, key = "cancelled", "cancelled"
                    except Exception as error:
                        status, key = f"failed ({error})", "failed"
                        self.log(f"FAILED {item['id']}: {error}")
                    counts[key] += 1
                    row = {"scene": item["id"],
                           "date": engine.scene_date(item),
                           "platform": engine.scene_platform(item),
                           "clouds_%": engine.scene_clouds(item),
                           "products": len(created),
                           "status": status,
                           "minutes": round(seconds / 60, 1)}
                    reports.setdefault(folder, []).append(row)
                    self.events.put(("scene", dict(row, key=key)))
        finally:
            with self._lock:
                self.closed = True
            self.scene_pool.shutdown(wait=True, cancel_futures=True)
            for pool in list(self.band_pools.values()):
                pool.shutdown(wait=True, cancel_futures=True)
            report_paths = []
            for folder, rows in reports.items():
                rows.sort(key=lambda r: r["date"])
                try:
                    report_paths.append(engine.save_report(folder, rows))
                except Exception as error:
                    self.log(f"Could not write report in {folder}: "
                             f"{error}")
            self.events.put(("done", dict(counts, reports=report_paths)))
