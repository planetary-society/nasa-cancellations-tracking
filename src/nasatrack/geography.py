"""Final publication pass: reported locations -> points -> versioned districts."""

import csv
import io
import json
import re
import sys
from collections import Counter
from pathlib import Path

from . import geocoding
from .districts import Districts, column, save_json, sitting_congress, write_if_changed

DATASETS = ("terminations", "descoped", "doge_claims", "pop_changes")
SOURCES = ("pop", "recipient")
VINTAGE_COLUMN = re.compile(r"\d+(?:st|nd|rd|th)_(?:(?:pop|recipient)_)?district")


def load_facilities(path):
    facilities = {}
    with path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row["state"], row["zip5"], row["zip4"])
            if key in facilities:
                raise ValueError(f"Duplicate facility key {key}")
            if row["lat"] or row["lon"]:
                facilities[key] = geocoding.point("facility", row["lat"], row["lon"], row["name"])
            else:
                facilities[key] = {"method": "unresolved", "quality": "reviewed facility"}
    return facilities


def facility(row, prefix, facilities):
    state = row[prefix + "_state"]
    zipcode = row[prefix + "_zip"]
    extension = row.get(prefix + "_zip4", "")
    return facilities.get((state, zipcode, extension)) or facilities.get((state, zipcode, ""))


def award_id(row):
    return row.get("award_id") or row.get("doge_award_id")


def matches(row, target):
    return target in (award_id(row), row["generated_award_id"])


def lookup_addresses(rows, facilities, cache, retry, target):
    """Look up every new street, or with `target` force-refresh only that award's."""
    addresses = {
        address
        for row in rows
        if (not target or matches(row, target))
        and (address := geocoding.street_address(row))
        and not facility(row, "recipient", facilities)
    }
    return geocoding.refresh(addresses, cache, retry=retry, force=addresses if target else ())


def candidates(row, facilities, cache):
    recipient = facility(row, "recipient", facilities)
    address = geocoding.street_address(row)
    if not recipient and address:
        recipient = cache.get(geocoding.key(address))
    pop = facility(row, "pop", facilities)
    # ZIP5 alone can span many seats. Borrow a street only with an exact non-default ZIP+4.
    if (
        not pop
        and row.get("pop_zip4") not in (None, "", "0000", "0001", "9998", "9999")
        and all(
            row.get("pop_" + part) == row.get("recipient_" + part)
            for part in ("state", "zip", "zip4")
        )
    ):
        pop = recipient
    return {"pop": pop, "recipient": recipient}


def enrich(row, facilities, cache, maps, congress):
    """Assign both locations on every map. Only the displayed point uses a fallback."""
    row.update(lat="", lon="", geocode_source="", geocode_method="unresolved")
    risk = []
    reasons = []
    for source, match in candidates(row, facilities, cache).items():
        field = source + "_district"
        row.setdefault("usaspending_" + field, row[field])
        state = row[source + "_state"]
        has_point = match and match["method"] != "unresolved"
        if not has_point:
            if state:
                reasons.append(source + " " + (match["quality"] if match else "no precise address"))
            for number in maps.files:
                row[column(number, source)] = maps.single_seat(number, state)
        else:
            for number in maps.files:
                district, near = maps.lookup(
                    number, match["lat"], match["lon"], state, match.get("viewport")
                )
                row[column(number, source)] = district
                if near:
                    risk.append(f"{source} {number}")

        # Preserve the two-digit fields consumed by the existing dashboard.
        current = row[column(congress, source)]
        row[field] = current[-2:]
        if not current:
            if has_point:
                reasons.append(source + " outside state or ambiguous")
            continue
        # A recipient point can also supply a marker for a work site in the same
        # at-large seat. Leave both district assignments independent of that choice.
        selected = row["geocode_source"]
        if selected and (row["lat"] or not has_point or row[column(congress, selected)] != current):
            continue
        row["geocode_source"] = source
        row["geocode_method"] = match["method"] if has_point else "at_large"
        if has_point:
            row["lat"] = f"{match['lat']:.6f}"
            row["lon"] = f"{match['lon']:.6f}"
    if not row["geocode_source"]:
        reasons.append("no resolved location")
    return reasons, risk


def read_tables(output):
    tables = {}
    for name in DATASETS:
        path = output / (name + ".csv")
        with path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            fields = reader.fieldnames or []
            rows = list(reader)
        if not rows and name in ("terminations", "doge_claims"):
            raise ValueError(f"Refusing to publish empty {name}")
        if fields and not {
            "pop_state",
            "pop_district",
            "recipient_state",
            "recipient_district",
            "generated_award_id",
        }.issubset(fields):
            raise ValueError(f"Missing location fields in {name}")
        if not fields and name == "descoped":
            fields = tables["terminations"][0]
        tables[name] = (fields, rows)
    return tables


def render_csv(fields, rows):
    buf = io.StringIO()
    # Fields left off the header (legacy or superseded columns) are dropped.
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode()


def publish(
    *,
    offline=False,
    retry=False,
    target=None,
    congress=None,
    reference=Path("reference"),
    output=Path("output"),
    reports=Path("reports/geography"),
):
    congress = sitting_congress() if congress is None else congress
    tables = read_tables(output)
    rows = [row for _, items in tables.values() for row in items]
    if target and not any(matches(r, target) for r in rows):
        raise ValueError(f"Unknown award {target}")
    path = reference / "geocache.json"
    cache = json.loads(path.read_text()) if path.exists() else {"addresses": {}, "maps": {}}
    addresses = cache["addresses"]
    if not isinstance(addresses, dict) or not isinstance(cache["maps"], dict):
        raise ValueError("Invalid geocache structure")
    if not path.exists() and (output / "congress.json").exists():
        raise ValueError("Restore the missing geocache before refreshing the release")
    for match in addresses.values():
        if match["method"] not in {"census", "nominatim", "impact_cache", "unresolved"}:
            raise ValueError("Invalid geocoding method")
        resolved = match["method"] != "unresolved"
        if resolved and not geocoding.valid_point(match["lat"], match["lon"]):
            raise ValueError("Invalid cached coordinates")
    maps = Districts(cache["maps"], reference / "districts")
    if congress not in maps.files:
        raise ValueError(f"No TIGER map for Congress {congress}")
    facilities = load_facilities(reference / "facility_locations.csv")
    calls = 0 if offline else lookup_addresses(rows, facilities, addresses, retry, target)
    vintages = [column(n, source) for n in sorted(maps.files) for source in SOURCES]
    columns = [
        "usaspending_pop_district",
        "usaspending_recipient_district",
        "lat",
        "lon",
        "geocode_method",
        "geocode_source",
        *vintages,
    ]
    audit = {"district_changes": [], "geocode_review": [], "boundary_risk": []}
    audit_fields = [
        "dataset",
        "award_id",
        "generated_award_id",
        "pop_state",
        "recipient_state",
        *columns,
        "reason",
    ]
    counts = Counter()
    pending = {}
    for name, (fields, items) in tables.items():
        if not fields:
            continue
        for row in items:
            reasons, risk = enrich(row, facilities, addresses, maps, congress)
            counts[name, row["geocode_source"], row["geocode_method"]] += 1
            entry = {k: row.get(k, "") for k in audit_fields}
            entry.update(dataset=name, award_id=award_id(row))
            audit["district_changes"].append(entry)
            if reasons:
                audit["geocode_review"].append(dict(entry, reason=", ".join(reasons)))
            if risk:
                audit["boundary_risk"].append(dict(entry, reason=", ".join(risk)))
        # Strip the legacy alias and rebuild numbered columns in numeric order.
        kept = [
            f
            for f in fields
            if f != "current_district" and f not in columns and not VINTAGE_COLUMN.fullmatch(f)
        ]
        pending[output / (name + ".csv")] = render_csv(kept + columns, items)
    reports.mkdir(parents=True, exist_ok=True)
    for name, entries in audit.items():
        pending[reports / (name + ".csv")] = render_csv(audit_fields, entries)
    pending[reports / "geocode_coverage.csv"] = render_csv(
        ["dataset", "source", "method", "count"],
        [dict(dataset=n, source=s, method=m, count=v) for (n, s, m), v in sorted(counts.items())],
    )
    # Compute and validate every output before replacing any part of the release.
    save_json(path, cache)
    for dest, data in pending.items():
        write_if_changed(dest, data)
    save_json(output / "congress.json", {"congress": congress})
    latest = max(maps.files)
    missing = sum(not any(row[column(latest, s)] for s in SOURCES) for row in rows)
    print(
        f"Dashboard Congress {congress}: {len(rows)} rows, {calls} requests, "
        f"{len(maps.indexes)} maps loaded, "
        f"{missing} without either district for Congress {latest}",
        file=sys.stderr,
    )
