"""Local Census TIGER maps and versioned point-in-polygon results."""

import argparse
import gzip
import hashlib
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path

import ijson
from shapely import Point, STRtree, box
from shapely.affinity import scale
from shapely.geometry import shape

MAPS = Path("reference/districts")
# The cancellations dashboard covers the 50 states, DC and Puerto Rico.
_FIPS = (
    "01 02 04 05 06 08 09 10 11 12 13 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 "
    "30 31 32 33 34 35 36 37 38 39 40 41 42 44 45 46 47 48 49 50 51 53 54 55 56 72"
)
_USPS = (
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR"
)
STATES = dict(zip(_FIPS.split(), _USPS.split(), strict=True))


def sitting_congress(now=None):
    now = (now or datetime.now(UTC)).astimezone(UTC)
    year = now.year - (now < datetime(now.year, 1, 3, 17, tzinfo=UTC))
    return (year - 1789) // 2 + 1


def column(number, source):
    suffix = (
        "th" if 11 <= number % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    )
    return f"{number}{suffix}_{source}_district"


def write_if_changed(path, data):
    """Atomically replace `path` with `data`, leaving an identical file untouched."""
    if not path.exists() or path.read_bytes() != data:
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)


def save_json(path, value):
    write_if_changed(
        path, (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    )


class Boundaries:
    @classmethod
    def load(cls, path, congress):
        # Materializing every coordinate pair as a Python list takes over a GiB.
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rb") as f:
            return cls(ijson.items(f, "features.item", use_float=True), congress)

    def __init__(self, features, congress):
        self.labels = []
        polygons = []
        for feature in features:
            p = feature["properties"]
            geoid = p["GEOID"]
            number = p[f"CD{congress}FP"]
            if (
                str(p["CDSESSN"]) != str(congress)
                or geoid != p["STATEFP"] + number
                or not re.fullmatch(r"\d{2}(?:\d{2}|ZZ)", geoid)
            ):
                raise ValueError(f"Invalid Census feature for Congress {congress}: {geoid}")
            if number == "ZZ" or p["STATEFP"] not in STATES:
                continue
            polygon = shape(feature["geometry"])
            if polygon.is_empty or polygon.geom_type not in ("Polygon", "MultiPolygon"):
                raise ValueError(f"Invalid geometry for {geoid}")
            self.labels.append(f"{STATES[p['STATEFP']]}-{number}")
            polygons.append(polygon)
        if not polygons or len(set(self.labels)) != len(polygons):
            raise ValueError("Empty or duplicate districts")
        self.tree = STRtree(polygons)

    def locate(self, lat, lon, state, viewport=None):
        point = Point(lon, lat)
        hits = self.tree.query(point, predicate="intersects")
        if len(hits) != 1 or not self.labels[hits[0]].startswith(state + "-"):
            return "", True
        if viewport:
            # A campus centre only represents the site if its entire extent fits.
            extent = box(*reversed(viewport["sw"]), *reversed(viewport["ne"]))
            if not extent.covers(point) or not self.tree.geometries[hits[0]].covers(extent):
                return "", True
        # Check for a neighbouring seat within 250 m, accounting for longitude scale.
        dy = 250 / 111320
        area = scale(point.buffer(dy), xfact=1 / math.cos(math.radians(lat)), origin=point)
        return self.labels[hits[0]], len(self.tree.query(area, predicate="intersects")) > 1


class Districts:
    """One lazy spatial index per vintage. Reuse results until its digest changes."""

    def __init__(self, cache, directory=MAPS):
        manifest = json.loads((directory / "manifest.json").read_text())
        self.files = {}
        self.indexes = {}
        self.cache = cache
        self.codes = {}
        for key, item in manifest.items():
            path = directory / item["file"]
            if path.name != f"tl_{item['year']}_us_cd{key}.geojson.gz":
                raise ValueError(f"Wrong boundary file for Congress {key}")
            with path.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            if digest != item["sha256"]:
                raise ValueError(f"TIGER checksum mismatch: {path}")
            if cache.get(key, {}).get("sha256") != digest:
                cache[key] = {"sha256": digest, "points": {}}
            self.files[int(key)] = path
            self.codes[int(key)] = set(item["districts"])
        if not {119, 120}.issubset(self.files):
            raise ValueError("Missing baseline congressional maps")

    def single_seat(self, number, state):
        for code in ("00", "98"):
            label = f"{state}-{code}"
            if label in self.codes[number]:
                return label
        return ""

    def lookup(self, number, lat, lon, state, viewport=None):
        key = f"{state} {lat:.6f} {lon:.6f}"
        if viewport:
            key += " " + json.dumps(viewport, sort_keys=True, separators=(",", ":"))
        points = self.cache[str(number)]["points"]
        if key not in points:
            if number not in self.indexes:
                self.indexes[number] = Boundaries.load(self.files[number], number)
            points[key] = self.indexes[number].locate(lat, lon, state, viewport)
        district, risk = points[key]
        if district and (district not in self.codes[number] or district[:2] != state):
            raise ValueError(f"Invalid cached district for {key}: {district}")
        return district, risk


def import_map(path, directory=MAPS):
    match = re.fullmatch(r"tl_(\d{4})_us_cd(\d+)\.geojson", path.name)
    if not match:
        raise ValueError("Expected tl_YYYY_us_cdNNN.geojson")
    year, key = match.groups()
    boundaries = Boundaries.load(path, int(key))
    if len(boundaries.labels) != 437 or {d[:2] for d in boundaries.labels} != set(STATES.values()):
        raise ValueError("Incomplete national TIGER file")
    directory.mkdir(exist_ok=True, parents=True)
    data = gzip.compress(path.read_bytes(), compresslevel=6, mtime=0)
    name = path.name + ".gz"
    (directory / name).write_bytes(data)
    manifest = directory / "manifest.json"
    entries = json.loads(manifest.read_text()) if manifest.exists() else {}
    entries[key] = {
        "file": name,
        "year": int(year),
        "sha256": hashlib.sha256(data).hexdigest(),
        "source": f"https://www2.census.gov/geo/tiger/TIGER{year}/CD/",
        "districts": sorted(boundaries.labels),
    }
    save_json(manifest, entries)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Import a national WGS84 TIGER district file")
    parser.add_argument("files", nargs="+", type=Path)
    for path in parser.parse_args().files:
        import_map(path)
