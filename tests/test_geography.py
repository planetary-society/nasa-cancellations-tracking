"""Geography is an independent final pass over all four award CSVs."""

import csv
import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests

from nasatrack import api, cli, districts, geocoding, geography
from nasatrack.schema import DogeClaimRow, read_csv

ADDRESS = ("10 TEST ST", "TESTVILLE", "TX", "75001")
MATCH = geocoding.point("census", 33, -97, "Exact")


def feature(n, code, left, right):
    return {
        "properties": {"GEOID": "48" + code, "STATEFP": "48", f"CD{n}FP": code, "CDSESSN": str(n)},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[left, 32], [right, 32], [right, 34], [left, 34], [left, 32]]],
        },
    }


def test_congress_transition_and_labels():
    assert districts.sitting_congress(datetime(2027, 1, 3, 16, 59, tzinfo=UTC)) == 119
    assert districts.sitting_congress(datetime(2027, 1, 3, 17, tzinfo=UTC)) == 120
    assert districts.sitting_congress(datetime(2028, 1, 1, tzinfo=UTC)) == 120
    assert districts.column(111, "recipient") == "111th_recipient_district"
    assert districts.column(121, "pop") == "121st_pop_district"


def test_tiger_border_and_state_guard():
    first = feature(119, "20", -98, -97)
    second = feature(119, "23", -97, -96)
    index = districts.Boundaries([first, second], 119)
    assert index.locate(33, -97.5, "TX") == ("TX-20", False)
    assert index.locate(33, -97.001, "TX") == ("TX-20", True)
    assert index.locate(33, -97, "TX") == ("", True)
    assert index.locate(33, -97.5, "CA") == ("", True)
    viewport = {"sw": [32.9, -97.6], "ne": [33.1, -96.9]}
    assert index.locate(33, -97.5, "TX", viewport) == ("", True)
    first["properties"]["CDSESSN"] = "120"
    with pytest.raises(ValueError, match="Invalid Census"):
        districts.Boundaries([first], 119)


@pytest.mark.parametrize(
    ("raw", "extension"),
    [
        ("0123", "0123"),
        ("750010123", "0123"),
        ("75001-0123", "0123"),
        ("750020123", ""),
        (None, ""),
    ],
)
def test_extensions(raw, extension):
    assert api.location_from_payload({"zip5": "75001", "zip4": raw}).zip4 == extension


def test_address_normalization_and_eligibility():
    row = base_row()
    assert geocoding.street_address(row) == ADDRESS
    assert (
        geocoding.street_address(dict(row, recipient_address1="10   test st. Suite 6")) == ADDRESS
    )
    assert geocoding.street_address(dict(row, recipient_address1="PO BOX 123")) is None
    assert geocoding.street_address(dict(row, recipient_name="REDACTED")) is None
    assert (
        geocoding.street_address(
            dict(row, recipient_address1="45TH FLOOR", recipient_address2="10 test st")
        )
        == ADDRESS
    )


def test_census_unordered_ids_and_conflicting_address():
    lines = (
        '1,original,No_Match\n0,original,Match,Exact,"10 TEST ST, TESTVILLE, TX, 75001","-97,33"\n'
    )
    result = geocoding.parse_census(lines, [ADDRESS] * 2)
    assert result[0] == MATCH
    assert result[1]["method"] == "unresolved"
    for other in ("CA, 75001", "TX, 75002"):
        wrong = geocoding.parse_census(lines.replace("TX, 75001", other), [ADDRESS] * 2)
        assert wrong[0]["method"] == "unresolved"
    with pytest.raises(ValueError, match="Incomplete"):
        geocoding.parse_census(lines, [ADDRESS] * 3)
    with pytest.raises(ValueError, match="Unexpected"):
        geocoding.parse_census(lines + lines, [ADDRESS] * 2)


def test_cache_deduplicates_and_retries_only_when_requested(monkeypatch):
    cache = {}
    monkeypatch.delenv("NOMINATIM_URL", raising=False)
    monkeypatch.setattr(geocoding, "census_batch", lambda a: [{"method": "unresolved"}])
    assert geocoding.refresh([ADDRESS, ADDRESS], cache) == 1
    assert geocoding.refresh([ADDRESS], cache) == 0
    monkeypatch.setattr(geocoding, "census_batch", lambda a: [MATCH])
    assert geocoding.refresh([ADDRESS], cache, retry=True) == 1
    assert geocoding.refresh([ADDRESS], cache, retry=True) == 0
    assert geocoding.refresh([ADDRESS], cache, force={ADDRESS}) == 1
    assert geocoding.refresh([("11 TEST ST", *ADDRESS[1:])], cache) == 1


def test_provider_outage_is_not_cached(monkeypatch):
    def unavailable(addresses):
        raise requests.Timeout()

    monkeypatch.setattr(geocoding, "census_batch", unavailable)
    monkeypatch.setattr(geocoding.time, "sleep", lambda delay: None)
    cache = {}
    assert geocoding.refresh([ADDRESS], cache) == 3
    assert not cache


def test_nominatim_rate_limit_and_cache(monkeypatch):
    delays = []
    monkeypatch.setattr(geocoding.time, "sleep", delays.append)
    monkeypatch.setattr(geocoding.time, "monotonic", lambda: 42)
    addresses = [ADDRESS, ("11 TEST ST", *ADDRESS[1:])]
    cache = {geocoding.key(a): {"method": "unresolved", "osm_pending": True} for a in addresses}
    monkeypatch.setattr(geocoding, "nominatim", lambda *args: {"method": "unresolved"})
    assert geocoding.refresh(addresses, cache, endpoint="https://example.org") == 2
    assert delays == [16]
    assert geocoding.refresh(addresses, cache, endpoint="https://example.org") == 0


def base_row():
    return dict(
        award_id="A",
        generated_award_id="CONT_AWD_A",
        recipient_name="TEST INC",
        recipient_address1=ADDRESS[0],
        recipient_city=ADDRESS[1],
        recipient_state="TX",
        recipient_zip="75001",
        recipient_zip4="0123",
        recipient_district="99",
        pop_state="TX",
        pop_city="TESTVILLE",
        pop_zip="75001",
        pop_zip4="0123",
        pop_district="99",
    )


def add_map(n, code, year=2026, extra=()):
    """Write a one-district Texas map for Congress `n` and register it in the manifest."""
    folder = Path("reference/districts")
    folder.mkdir(parents=True, exist_ok=True)
    data = gzip.compress(json.dumps({"features": [feature(n, code, -98, -96)]}).encode())
    filename = f"tl_{year}_us_cd{n}.geojson.gz"
    (folder / filename).write_bytes(data)
    manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    manifest[str(n)] = {
        "file": filename,
        "year": year,
        "sha256": hashlib.sha256(data).hexdigest(),
        "districts": ["TX-" + code, *extra],
    }
    districts.save_json(manifest_path, manifest)


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for n, code in [(119, "20"), (120, "23")]:
        add_map(n, code, extra=("AK-00", "DC-98"))
    Path("reference/facility_locations.csv").write_text("state,zip5,zip4,name,lat,lon\n")
    Path("output").mkdir()
    for name in geography.DATASETS:
        row = base_row()
        if name == "doge_claims":
            row.update(doge_award_id=row.pop("award_id"), claim_type="contract")
        (Path("output") / (name + ".csv")).write_bytes(geography.render_csv(row, [row]))
    monkeypatch.setattr(geocoding, "census_batch", lambda a: [MATCH])
    monkeypatch.delenv("NOMINATIM_URL", raising=False)
    return Path("output/terminations.csv")


def published(path):
    with path.open() as f:
        return next(csv.DictReader(f))


def test_publication_and_rollover(bundle, monkeypatch):
    legacy = dict(
        base_row(),
        current_district="TX-99",
        **{"119th_district": "TX-99", "120th_district": "TX-99", "118th_pop_district": "TX-99"},
    )
    bundle.write_bytes(geography.render_csv(legacy, [legacy]))
    cli.main(["geocode", "--congress", "119"])
    row = published(bundle)
    assert "current_district" not in row
    assert not {"119th_district", "120th_district", "118th_pop_district"}.intersection(row)
    assert list(row)[-4:] == [
        "119th_pop_district",
        "119th_recipient_district",
        "120th_pop_district",
        "120th_recipient_district",
    ]
    assert row["119th_pop_district"] == row["119th_recipient_district"] == "TX-20"
    assert row["120th_pop_district"] == row["120th_recipient_district"] == "TX-23"
    assert row["pop_district"] == row["recipient_district"] == "20"
    assert row["lat"] == "33.000000" and row["lon"] == "-97.000000"
    assert row["geocode_source"] == "pop"
    assert row["usaspending_pop_district"] == "99"
    assert (
        read_csv("output/doge_claims.csv", DogeClaimRow, source_districts=True)[0].pop_district
        == "99"
    )
    before = {p: p.read_bytes() for p in Path(".").rglob("*") if p.is_file()}
    monkeypatch.setattr(districts, "Boundaries", lambda *a: pytest.fail("warm map load"))
    monkeypatch.setattr(geocoding, "census_batch", lambda *a: pytest.fail("duplicate lookup"))
    geography.publish(congress=119)
    assert all(p.read_bytes() == v for p, v in before.items())
    cli.main(["geocode", "--offline", "--congress", "120"])
    assert published(bundle)["pop_district"] == "23"
    assert published(bundle)["120th_pop_district"] == "TX-23"
    assert json.loads(Path("output/congress.json").read_text()) == {"congress": 120}


def test_no_usaspending_fallback_and_mismatched_zip(bundle):
    geography.publish(offline=True, congress=119)
    assert published(bundle)["pop_district"] == published(bundle)["recipient_district"] == ""
    row = dict(base_row(), pop_zip4="0124")
    bundle.write_bytes(geography.render_csv(row, [row]))
    geography.publish(congress=119)
    result = published(bundle)
    assert result["geocode_source"] == "recipient" and result["pop_district"] == ""
    assert result["recipient_district"] == "20"
    assert result["119th_pop_district"] == result["120th_pop_district"] == ""
    assert result["119th_recipient_district"] == "TX-20"
    assert result["120th_recipient_district"] == "TX-23"


def test_facility_priority_and_reviewed_unassigned(bundle):
    Path("reference/facility_locations.csv").write_text(
        "state,zip5,zip4,name,lat,lon\nTX,75001,,Campus,33,-97\nTX,75001,0123,Split,,\n"
    )
    geography.publish(offline=True, congress=119)
    assert published(bundle)["geocode_method"] == "unresolved"
    row = dict(base_row(), pop_zip4="4567")
    bundle.write_bytes(geography.render_csv(row, [row]))
    geography.publish(offline=True, congress=119)
    assert published(bundle)["geocode_method"] == "facility"


@pytest.mark.parametrize("seat", ["AK-00", "DC-98"])
def test_single_seat_without_false_marker(bundle, seat):
    row = dict(base_row(), pop_state=seat[:2])
    bundle.write_bytes(geography.render_csv(row, [row]))
    geography.publish(offline=True, congress=119)
    result = published(bundle)
    assert result["119th_pop_district"] == result["120th_pop_district"] == seat
    assert result["119th_recipient_district"] == result["120th_recipient_district"] == ""
    assert not result["lat"]
    geography.publish(congress=119)
    result = published(bundle)
    assert result["119th_pop_district"] == result["120th_pop_district"] == seat
    assert result["119th_recipient_district"] == "TX-20"
    assert result["120th_recipient_district"] == "TX-23"


def test_stage_refuses_unavailable_or_corrupt_map(bundle):
    before = bundle.read_bytes()
    with pytest.raises(ValueError, match="No TIGER"):
        geography.publish(congress=121)
    Path("reference/districts/tl_2026_us_cd119.geojson.gz").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        geography.publish(congress=119)
    assert bundle.read_bytes() == before and not Path("output/congress.json").exists()


def test_map_digest_invalidates_only_one_congress(bundle):
    geography.publish(congress=119)
    add_map(120, "19")
    geography.publish(offline=True, congress=120)
    result = published(bundle)
    assert result["119th_pop_district"] == result["119th_recipient_district"] == "TX-20"
    assert result["120th_pop_district"] == result["120th_recipient_district"] == "TX-19"


def test_new_congress_appends_numbered_pair_to_existing_exports(bundle):
    geography.publish(congress=119)
    add_map(121, "07", year=2028)
    geography.publish(offline=True, congress=119)
    for name in geography.DATASETS:
        row = published(bundle.with_name(name + ".csv"))
        assert "current_district" not in row
        assert list(row.items())[-6:] == [
            ("119th_pop_district", "TX-20"),
            ("119th_recipient_district", "TX-20"),
            ("120th_pop_district", "TX-23"),
            ("120th_recipient_district", "TX-23"),
            ("121st_pop_district", "TX-07"),
            ("121st_recipient_district", "TX-07"),
        ]


def test_real_tiger_redistricting():
    # Full resolution regression points independent of the committed coordinate cache.
    maps = districts.Districts({})
    for site, lat, lon, before, after in [
        ("SwRI", 29.442593, -98.613904, "TX-20", "TX-23"),
        ("Malin", 32.9049526, -117.1921857, "CA-51", "CA-50"),
        ("Qualcomm", 32.8961271, -117.1957412, "CA-51", "CA-50"),
        ("Michoud", 30.022337, -89.923731, "LA-01", "LA-02"),
    ]:
        assert maps.lookup(119, lat, lon, before[:2])[0] == before, site
        assert maps.lookup(120, lat, lon, before[:2])[0] == after, site


def test_daily_restores_previous_release_on_invalid_cache(bundle, monkeypatch):
    before = bundle.read_bytes()
    monkeypatch.setattr(
        cli, "run_daily", lambda args: bundle.write_bytes(before.replace(b"TEST INC", b"NEW INC"))
    )
    Path("reference/geocache.json").write_text("corrupt")
    with pytest.raises(ValueError):
        cli.main(["daily"])
    assert bundle.read_bytes() == before


def test_nominatim_matches_only_a_unique_plausible_address(monkeypatch):
    item = {
        "lat": "33",
        "lon": "-97",
        "address": {
            "road": "Test Street",
            "postcode": "75001",
            "house_number": "10",
            "ISO3166-2-lvl4": "US-TX",
        },
    }
    response = requests.Response()
    response.status_code = 200
    monkeypatch.setattr(requests, "get", lambda *a, **k: response)
    for items, method in [([item], "nominatim"), ([item, item], "unresolved"), ([], "unresolved")]:
        response._content = json.dumps(items).encode()
        assert geocoding.nominatim("https://example.org", ADDRESS)["method"] == method
    item["address"]["road"] = "Other Road"
    response._content = json.dumps([item]).encode()
    assert geocoding.nominatim("https://example.org", ADDRESS)["method"] == "unresolved"
