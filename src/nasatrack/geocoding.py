"""Deduplicated public business address lookups. Never geocode a ZIP centroid."""

import csv
import io
import os
import re
import sys
import time
from datetime import UTC, datetime

import requests

from .districts import STATES

CENSUS = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_BATCH_SIZE = 1000
USER_AGENT = "nasatrack/1.0 (https://github.com/planetary-society/nasa-cancellations-tracking)"
UNITS = re.compile(r"\s+(?:(?:STE|SUITE|UNIT|FL|FLOOR|RM|ROOM|APT|BLDG|BUILDING)\s+|#\s*)[\w-]+$")


def normalize(value):
    return " ".join(re.sub(r"[.,]", " ", value.upper()).split())


def street_address(row):
    """Identify a distinct street location, omitting suite numbers and ZIP extensions."""
    state = row["recipient_state"].upper()
    street = normalize(row["recipient_address1"])
    if re.fullmatch(r"\d+(ST|ND|RD|TH)? (FLOOR|FL)", street):
        street = normalize(row.get("recipient_address2", ""))
    street = UNITS.sub("", re.sub(r" \d+(?:ST|ND|RD|TH) FLOOR$", "", street))
    city = normalize(row["recipient_city"])
    zipcode = row["recipient_zip"]
    recipient = (row.get("recipient_name") or row.get("recipient") or "").upper()
    if (
        state not in STATES.values()
        or not city
        or not re.fullmatch(r"\d{5}", zipcode)
        or not re.match(r"^\d+\S* .+", street)
        or re.search(r"REDACTED|MULTIPLE RECIPIENTS|INDIVIDUAL RECIPIENT", recipient)
        or "REDACTED" in street
    ):
        return None
    return street, city, state, zipcode


def valid_point(lat, lon):
    return -90 < lat < 90 and -180 <= lon <= 180


def point(method, lat, lon, quality):
    lat, lon = round(float(lat), 6), round(float(lon), 6)
    if not valid_point(lat, lon):
        raise ValueError("Invalid geographic coordinates")
    return {"method": method, "lat": lat, "lon": lon, "quality": quality}


def parse_census(text, addresses):
    """Batch responses are unordered. Reject partial, malformed and duplicate IDs."""
    results = {}
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        idx = int(row[0])
        if idx in results or not 0 <= idx < len(addresses):
            raise ValueError("Unexpected Census result ID")
        street, _, state, zipcode = addresses[idx]
        status = row[2]
        if status == "Match":
            matched = [s.strip() for s in row[4].upper().split(",")]
            if matched[-2:] == [state, zipcode] and matched[0].split()[0] == street.split()[0]:
                lon, lat = row[5].split(",")
                results[idx] = point("census", lat, lon, row[3])
                continue
            status = "address mismatch"
        elif status not in {"No_Match", "Tie"}:
            raise ValueError(f"Unexpected Census result: {status}")
        results[idx] = {"method": "unresolved", "quality": status}
    if len(results) != len(addresses):
        raise ValueError("Incomplete Census batch")
    return [results[i] for i in range(len(addresses))]


def census_batch(addresses):
    payload = io.StringIO()
    writer = csv.writer(payload)
    for i, address in enumerate(addresses):
        writer.writerow([i, *address])
    response = requests.post(
        CENSUS,
        files={"addressFile": ("lookup.csv", payload.getvalue())},
        data={"benchmark": "4"},
        timeout=(10, 120),
    )
    response.raise_for_status()
    return parse_census(response.content.decode("utf-8-sig"), addresses)


def nominatim(endpoint, address):
    street, city, state, zipcode = address
    response = requests.get(
        endpoint.rstrip("/") + "/search",
        params={
            "street": street,
            "city": city,
            "state": state,
            "postalcode": zipcode,
            "countrycodes": "us",
            "format": "jsonv2",
            "addressdetails": 1,
            "limit": 3,
        },
        headers={"User-Agent": USER_AGENT},
        timeout=(10, 30),
    )
    response.raise_for_status()
    hits = []
    for item in response.json():
        details = item.get("address", {})
        if (
            details.get("ISO3166-2-lvl4") == "US-" + state
            and details.get("postcode", "")[:5] == zipcode
            and details.get("house_number", "").upper() == street.split()[0]
            and set(normalize(details.get("road", "")).split()).intersection(street.split()[1:])
        ):
            hits.append(item)
    if len(hits) == 1:
        return point("nominatim", hits[0]["lat"], hits[0]["lon"], "house number")
    return {"method": "unresolved", "quality": "no unique street match"}


def key(address):
    return ", ".join(address)


def refresh(addresses, cache, *, retry=False, force=(), endpoint=None):
    """Cache permanent outcomes only. A failed refresh never evicts a good entry."""
    endpoint = endpoint or os.getenv("NOMINATIM_URL")
    today = datetime.now(UTC).date().isoformat()
    addresses = sorted(set(addresses))
    pending = []
    for address in addresses:
        previous = cache.get(key(address))
        if not previous or address in force or (retry and previous["method"] == "unresolved"):
            pending.append(address)
    count = 0
    # The Census batch service caps a request at 10,000 rows and slows sharply
    # with size; small chunks keep each request inside the read timeout.
    for start in range(0, len(pending), CENSUS_BATCH_SIZE):
        chunk = pending[start : start + CENSUS_BATCH_SIZE]
        results = None
        for attempt in range(3):
            count += 1
            try:
                results = census_batch(chunk)
                break
            except (requests.RequestException, ValueError) as e:
                # A ValueError is a 200 carrying an error page or a partial batch:
                # an outage, not data. Rate limits and outages defer to the next run.
                response = getattr(e, "response", None)
                status = response.status_code if response is not None else None
                if status and 400 <= status < 500 and status != 429:
                    raise
                if status == 429 or isinstance(e, ValueError) or attempt == 2:
                    print(
                        f"Census unavailable, leaving {len(pending) - start} for retry: {e}",
                        file=sys.stderr,
                    )
                    break
                time.sleep(2**attempt)
        if results is None:
            break
        for address, match in zip(chunk, results, strict=True):
            previous = cache.get(key(address))
            if match["method"] == "unresolved" and previous and previous["method"] != "unresolved":
                continue
            cache[key(address)] = {**match, "date": today}
            if endpoint and match["method"] == "unresolved":
                cache[key(address)]["osm_pending"] = True
    if endpoint:
        # One process, one request every 16 seconds, including after failed requests.
        previous_call = None
        for address in addresses:
            entry = cache.get(key(address))
            if not entry or not entry.get("osm_pending"):
                continue
            if previous_call is not None:
                time.sleep(max(0, 16 - (time.monotonic() - previous_call)))
            previous_call = time.monotonic()
            count += 1
            try:
                result = nominatim(endpoint, address)
            except requests.RequestException as e:
                print(f"Nominatim unavailable, deferring remaining addresses: {e}", file=sys.stderr)
                break
            cache[key(address)] = {**result, "osm_checked": True, "date": today}
    return count
