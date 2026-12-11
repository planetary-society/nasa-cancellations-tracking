# NASA Cancellations Tracking

Tracks NASA contract and grant **terminations for convenience** since 2025-01-20, plus the
[DOGE](https://doge.gov/savings) claims about NASA awards and suspicious period-of-performance
pull-backs.

## Outputs

Each run derives CSVs in `output/`. The previous source parts supply award IDs for follow-up
queries, and `git diff` records changes to the published files.

| File                                                             | Contents                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `output/terminations.csv`                                        | One row per terminated award: identity, the terminating transaction (date, F/N code, mod, amount, description), the award's current USASpending summary (`award_description`), explicit type code, recipient/place-of-performance locations and congressional districts, total obligated and potential value, how it was detected (`action_code` / `description` / `both`), which door(s) found it (`api` / `mirror`), and any human override status. |
| `output/descoped.csv`                                            | Same schema as `terminations.csv`, for awards that were pulled back rather than ended: NASA de-scoped part of the work and the award lives on. A row lands here when a human marked it `descoped` in `verification/dropped_award_status.csv`, or when its detection basis is de-scope language and its transaction carries no standalone FPDS `F` code.                                                                                               |
| `output/doge_claims.csv`                                         | Every NASA claim on DOGE's wall of receipts, beside what USASpending factually says about the same award: found or not, explicit termination transaction or not, latest action, current obligation and end date, type code, recipient/POP locations and districts, potential value, and whether a later transaction vacated the termination. No verdicts.                                                                                             |
| `output/pop_changes.csv`                                         | Mirror leads for awards whose current period of performance is more than 90 days shorter than its longest point in the tracking window. Includes the last shortening date, original and current end dates, recipient, locations and amounts. |
| `output/cancellations_for_convenience_awards_by_fiscal_year.csv` | Distinct NASA awards terminated for convenience per fiscal year since FY2010. Each award counts once in its supported termination year. The mirror refresh includes years with zero awards and the current partial fiscal year. |

The fiscal-year report uses the local mirror and reaches back to FY2010. FY2025 includes
terminations from October 1, 2024 onward. Each award counts once, with the same human
overrides and de-scope rules as the published list. When the original modification is missing,
a settlement can establish the fiscal year if it explicitly identifies the same award and
the date its termination for convenience was issued. Conflicting dates or a subsequent
rescission disqualify that evidence. The settlement keeps its own transaction date.

## The two doors

Both doors normalize into one `Txn` shape and run the **same** Python acceptance logic
(`src/nasatrack/criteria.py`); their queries are only prefilters.

- **USASpending API** (`nasatrack api`) — runs daily in CI. A keyword sweep over
  contracts, IDVs, and grants, plus an F/N action-code sweep over a rolling window
  (`--lookback-days`, default 120).
- **Local USASpending mirror** (`nasatrack mirror`) — a full Postgres copy of the
  USASpending dump on the operator's LAN, run ~monthly. Covers the whole window with a
  WHERE clause on action codes and a description regex, and produces `pop_changes.csv`
  and the fiscal-year cancellation counts.

Each source writes its accepted terminations and latest dated exclusions under `output/parts/`.
Both sources recheck previously tracked awards. The merge matches generated award IDs and uses
a native ID only when it identifies one award of the same type. An exclusion from either
source clears earlier terminations, including an older entry from the other source. A later
termination can qualify the award again. CI commits its own part. The merge
routes an award to `descoped.csv` instead of `terminations.csv` when a human marked it
`descoped` or its detection basis is de-scope language without a standalone FPDS `F` code.

## Methodology (short form)

An award counts as terminated for convenience only on **explicit** evidence: an FPDS `F`
action code, or explicit terminate-for-convenience language in a transaction description
(including NASA's observed misspellings). An `N` ("legal contract cancellation") code counts
only when the description also carries termination language — NASA applies `N` to routine
admin actions. A modification settling an earlier termination cannot establish a new
termination date. FPDS cause/default codes and explicit cause/default language clear an
earlier termination for convenience. Conflicting code and prose appear in the source parts
with `detected_by=code_conflict` and are flagged in the run log for review. Rescissions,
reinstatements and vacaturs also clear earlier terminations. Human adjudications
in `verification/dropped_award_status.csv` (read-only, human-owned) can exclude or annotate
rows, never add them.

For period-of-performance leads, `window_peak_end_date` is the latest end date in effect
from January 20, 2025 onward, including the date in effect when the window opened.
`days_shortened` measures the reduction from that peak to the current end date.
`last_shortened_date` records the most recent modification that moved the end date earlier.
`max_end_date` retains the lifetime maximum and `last_action_date` includes all modifications.

## Running

```sh
uv sync --group dev     # or: just sync
just --list             # lint / test / api / mirror / doge / merge / all
uv run nasatrack daily  # CI runs DOGE, API, merge and geographic enrichment
```

To connect to the local USAspending mirror, copy `.env.example` to `.env` (or edit your
existing `.env`). Fill in `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`,
and `POSTGRES_PASSWORD`, then run `uv run nasatrack mirror`. Existing `DATABASE_URI`
and `DB_USER`/`DB_PASS`/`DB_HOST` (or `DB_URI`)/`DB_PORT`/`DB_NAME` configurations
also work. The command prints a skip notice if settings are missing or the connection fails.

## Geography

The final pass enriches terminations, de-scopes, DOGE claims and period-of-performance
leads. The daily job commits the four exports, the API part, the geocache and
`output/congress.json` together after a successful run. Standalone fetches also run
enrichment. The `merge` command works offline. The fiscal-year series is independent.

| Columns | Interpretation |
| --- | --- |
| `recipient_zip4`, `pop_zip4` | ZIP extensions, kept as strings alongside the original ZIP5s |
| `lat`, `lon` | WGS84 decimal degrees for the selected location. Blank when no reliable point exists |
| `geocode_source` | `pop` for the reported work location or `recipient` for the fallback |
| `geocode_method` | `facility`, `impact_cache`, `census`, `nominatim`, `at_large` or `unresolved` |
| `119th_pop_district`, `120th_pop_district` | Place of performance (work site) on each Congress's Census map, e.g. TX-20 and TX-23 |
| `119th_recipient_district`, `120th_recipient_district` | Award recipient's address on each Congress's Census map |
| `pop_district`, `recipient_district` | Two-digit codes for the dashboard release in `output/congress.json`. The dashboard prefers the work district and falls back to the recipient |
| `usaspending_pop_district`, `usaspending_recipient_district` | Original source values for comparison only |

Each Congress has two independent district columns. The highest numbered pair
gives the latest geography. Adding the next map appends `121st_pop_district`
and `121st_recipient_district`. A blank means that location could not be resolved
on that map. The dashboard and map marker can fall back to the recipient without
copying its district into the work site column.

The tracker retains reported locations. It checks reviewed facilities by state and
ZIP+4, then by state and ZIP5. A reviewed entry with blank coordinates deliberately
leaves that site unresolved. USAspending generally omits the work site street address.
The tracker uses the recipient street for a work site only when both share the
same state and full, non-default ZIP+4. Otherwise an unresolved work district falls
back to the recipient. A recipient point may describe an administrative office.
At-large states use 00 and DC and Puerto Rico use 98, even without a precise point.
Ambiguous boundary hits and locations outside the expected state remain unassigned.
The maps cover the 50 states, DC and Puerto Rico.

### Refreshing geography

```sh
just geocode                          # resolve new addresses without fetching awards
just geocode --offline                # use only local evidence
just geocode --retry-unresolved       # retry cached misses
just geocode --award-id 80GSFC23CA005 # refresh an address by native or generated ID
just geocode --offline --congress 120 # stage a specific Congress in output/
just geocode --offline                # restore the sitting Congress
```

The dashboard release changes at noon Eastern on January 3 of odd-numbered years.
An override rewrites the local exports and marker. Keep them together when publishing.
Missing or inconsistent maps stop the release. Coordinate and district caches live
in `reference/geocache.json`. A corrected street address creates a new lookup key.
Suite numbers are omitted so tenants of one building can share a match. A forced
refresh also affects other rows sharing the address. Transient failures can retry
on the next run. A definitive miss is cached until explicitly retried.

Initial ZIP extensions came from matching award IDs and locations in the local
mirror. The starting cache includes previously geocoded street matches from
`nasa-spending-impact-generator` (`impact_cache`). Imported campus centres are
accepted only when their whole viewport fits within one district on the relevant
map. No sibling checkout, database connection or paid API key is needed to geocode.

New public street addresses are submitted in a batch to the
[Census Geocoder](https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html).
Census points can be interpolated along a street. The optional Nominatim fallback
uses address search on new Census misses. Set the `NOMINATIM_URL` environment
variable or GitHub Actions repository variable to the provider's base URL to
enable it. For recurring tasks use a provider permitting automated lookups.
Before using the public endpoint, read the
[Nominatim usage policy](https://operations.osmfoundation.org/policies/nominatim/).
It discourages periodic use and requires attribution, an identifying client,
caching, one machine and one thread. This tracker spaces calls by at least
16 seconds and defers failures. Never submit personal or confidential addresses.
Nominatim-derived locations include data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)
under the ODbL. Keep that attribution with reused data.

### Reviewing and updating references

Each run writes local reports to `reports/geography/`. CI uploads them as the
`geographic-audit` artifact. Compare all assignments in `district_changes.csv`,
check missing evidence and fallbacks in `geocode_review.csv`, and review points
within about 250 m of another district or outside a unique polygon in
`boundary_risk.csv`. Counts by dataset, source and method are in `geocode_coverage.csv`.

Refresh `reference/facility_locations.csv` from the generator's file, review the diff
and run `just geocode --offline`. A blank ZIP extension applies to the entire ZIP5.
Do not import award-specific work-site substitutions.

To add a Congress, combine the full-resolution [Census TIGER/Line](https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.html)
district shapefiles into a national WGS84 GeoJSON retaining Census attributes.
Use the latest corrections, including the [Missouri correction for Congress 120](https://www.census.gov/programs-surveys/geography/technical-documentation/user-note/120cd.html).
Run `just import-map /path/to/tl_YYYY_us_cdNNN.geojson`, then `just geocode --offline`.
The importer validates the session and coverage and writes compressed geometry
and a manifest with source, year, codes and SHA-256. A new digest invalidates only
that Congress's spatial cache. Review the reports, run `just test`, and include
the updated references, cache, exports and marker in the same change.

## Frozen archive

`consolidated/`, `data/`, and the machine-written files in `verification/` are the previous
system's history (April 2025 – August 2026). They are kept for reference and citation but are
no longer read or written by any code.
