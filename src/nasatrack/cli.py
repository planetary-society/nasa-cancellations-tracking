"""NASA award tracking and geographic enrichment.

Each subcommand is one door plus the deterministic merge that publishes:

    api    fetch -> parts/api_terminations.csv    -> merge   (daily, in CI)
    mirror fetch -> parts/mirror_terminations.csv -> merge   (local, ~monthly)
           (also writes pop_changes.csv and the fiscal-year counts)
    doge   fetch -> doge_claims.csv                          (independent)
    merge  parts + human overrides -> terminations.csv       (no network)
           (also writes descoped.csv, the awards pulled back but not ended)
    daily  doge, then api, merge and geocode               (what CI runs)
    geocode  enrich published rows from cached points and TIGER maps

`daily` never touches the mirror: CI has no route to the mirror host, and the
committed mirror part is what keeps mirror-only awards from vanishing on a CI
run. Paths are fixed constants relative to the repo root - the pipeline has one
output layout and nothing here is configurable.

stdout carries one summary line per step and nothing else; notices, warnings
and the mirror's staleness line go to stderr.
"""

import argparse
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from nasatrack import api, criteria, doge, geography, mirror, terminations
from nasatrack.schema import DogeClaimRow, TerminationRow, read_csv, write_csv

OUTPUT_DIR = Path("output")
PARTS_DIR = OUTPUT_DIR / "parts"

TERMINATIONS_CSV = OUTPUT_DIR / "terminations.csv"
DESCOPED_CSV = OUTPUT_DIR / "descoped.csv"
DOGE_CSV = OUTPUT_DIR / "doge_claims.csv"
POP_CHANGES_CSV = OUTPUT_DIR / "pop_changes.csv"
FISCAL_YEAR_CSV = OUTPUT_DIR / "cancellations_for_convenience_awards_by_fiscal_year.csv"
FISCAL_YEAR_START = 2010
API_PART = PARTS_DIR / "api_terminations.csv"
MIRROR_PART = PARTS_DIR / "mirror_terminations.csv"
MIRROR_RUN = PARTS_DIR / "mirror_run.json"

# Human-owned, read-only to this program.
OVERRIDES_CSV = Path("verification") / "dropped_award_status.csv"


# ---------------------------------------------------------------------------
# The merge step, which the fetch subcommands end in
# ---------------------------------------------------------------------------


def _mirror_staleness(mirror_run) -> str:
    """How old the committed mirror part is, for the run log."""
    mirror_run = Path(mirror_run)
    if not mirror_run.exists():
        return "no mirror part yet"
    run = json.loads(mirror_run.read_text(encoding="utf-8"))
    return f"mirror part from {run.get('ran_at', 'unknown')}, {run.get('rows', 0)} rows"


def merge_step(
    *,
    api_part=API_PART,
    mirror_part=MIRROR_PART,
    mirror_run=MIRROR_RUN,
    overrides=OVERRIDES_CSV,
    output=TERMINATIONS_CSV,
    descoped_output=DESCOPED_CSV,
) -> None:
    """Publish terminations.csv and descoped.csv from the two parts and the human overrides."""
    api_rows = read_csv(api_part, TerminationRow)
    mirror_rows = read_csv(mirror_part, TerminationRow)
    rows, warnings = terminations.apply_overrides(
        terminations.merge(api_rows, mirror_rows), terminations.load_overrides(overrides)
    )
    rows, descoped = terminations.partition_descoped(rows)
    # The same tripwire the fetch doors carry: the published file is the point
    # of this program, and every part it is built from only ever gains rows.
    # Zero is a broken read of the parts, not an empty week. It guards the
    # terminations rows only: the de-scoped set is a handful of awards and can
    # legitimately be small or empty.
    if not rows:
        raise SystemExit(
            "merge produced 0 rows - refusing to publish an empty terminations.csv; "
            "the part files or the override file look wrong"
        )
    write_csv(output, rows)
    write_csv(descoped_output, descoped)

    for warning in warnings:
        print(warning, file=sys.stderr)
    conflicts = {
        (r.award_id, r.action_date, r.modification_number)
        for r in [*api_rows, *mirror_rows]
        if r.detected_by == "code_conflict"
    }
    for award_id, action_date, modification in sorted(conflicts):
        print(
            f"review FPDS code and description for {award_id}, {action_date}, mod {modification}",
            file=sys.stderr,
        )
    print(_mirror_staleness(mirror_run), file=sys.stderr)
    both = sum(1 for row in rows if terminations.source_count(row) > 1)
    api_anchors = sum(r.detected_by not in terminations.EXCLUSION_REASONS for r in api_rows)
    mirror_anchors = sum(r.detected_by not in terminations.EXCLUSION_REASONS for r in mirror_rows)
    print(
        f"{Path(output).name}: {len(rows)} rows "
        f"(api {api_anchors}, mirror {mirror_anchors}, both {both})"
    )
    print(f"{Path(descoped_output).name}: {len(descoped)} rows")


def _write(path, rows, *, order=False) -> int:
    """Write one output file and log it. Returns the row count.

    Every non-merge write goes through here, so the run log's one-line-per-file
    format lives in exactly one place. `order` applies the published termination
    sort, which the part files need and the other outputs arrive already sorted.
    """
    rows = terminations.order(rows) if order else list(rows)
    write_csv(path, rows)
    print(f"{Path(path).name}: {len(rows)} rows")
    return len(rows)


def _part_rows(accepted, exclusions):
    """Keep anchors and dated exclusions together so the merge sees both from the same run."""
    return [terminations.txn_to_row(txn) for txn in accepted] + [
        terminations.txn_to_row(txn, detected_by=criteria.exclusion_reason(txn))
        for txn in exclusions
    ]


def _tracked_awards():
    return read_csv(API_PART, TerminationRow) + read_csv(MIRROR_PART, TerminationRow)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def run_api(args, client=None) -> None:
    """USAspending API door, then publish.

    An empty result is treated as a broken run, not as news: around 170 accepted
    awards stand in the window and the door only ever gains rows, so zero means
    the sweeps stopped matching - a renamed field or a filter that silently
    stopped filtering. The old pipeline's FPDS source died in exactly this
    shape, quietly publishing nothing.
    """
    accepted, exclusions = api.fetch_termination_verdicts(
        client, lookback_days=args.lookback_days, tracked_awards=_tracked_awards()
    )
    if not accepted:
        raise SystemExit(
            "API door returned 0 awards - refusing to publish an empty part; "
            "a field rename or filter break upstream looks exactly like this"
        )
    _write(API_PART, _part_rows(accepted, exclusions), order=True)
    merge_step()


def run_mirror(args) -> bool:
    """Local Postgres mirror door, then publish. A missing mirror is not a failure.

    The mirror is LAN-only and optional, so a machine without it exits clean:
    the committed part file stays exactly as it was.
    """
    if not mirror.is_configured():
        print("mirror not configured on this machine; skipping", file=sys.stderr)
        return False
    # Every query the published merge depends on runs before ANY file is
    # written. The POP query takes minutes and can time out; writing the part
    # first would leave a rewritten part file, a fresh sidecar and a
    # terminations.csv that was never re-merged - the published file out of
    # sync with the part it claims to come from. A failure here leaves the
    # tree exactly as it was.
    try:
        accepted, exclusions = mirror.fetch_termination_verdicts(tracked_awards=_tracked_awards())
        if not accepted:
            raise SystemExit("mirror returned 0 awards - preserving the previous mirror run")
        pop_changes = mirror.fetch_pop_changes()
    except mirror.LocalMirrorUnavailableError as exc:
        print(f"mirror unavailable, skipping: {exc}", file=sys.stderr)
        return False
    count = _write(MIRROR_PART, _part_rows(accepted, exclusions), order=True)
    MIRROR_RUN.write_text(
        json.dumps({"ran_at": datetime.now(UTC).isoformat(), "rows": count}) + "\n",
        encoding="utf-8",
    )
    _write(POP_CHANGES_CSV, pop_changes)
    merge_step()
    # The fiscal-year counts are mirror-only and never merged, so they run
    # after the sync block. This is a SECOND full candidate scan - a strict
    # superset of the door's own, back to FY2010 - deliberately sequenced so
    # its failure, or its runtime, can never cost the part file or the POP
    # result in the source part. The CLI restores public exports on failure.
    history = mirror.fetch_termination_txns(
        window_start=date(FISCAL_YEAR_START - 1, 10, 1).isoformat(),
        timeout_s=mirror.FY_HISTORY_TIMEOUT_S,
    )
    _write(
        FISCAL_YEAR_CSV,
        terminations.count_by_fiscal_year(
            history,
            terminations.load_overrides(OVERRIDES_CSV),
            start_fiscal_year=FISCAL_YEAR_START,
            today=datetime.now(UTC).date(),
        ),
    )

    return True


def run_doge(args, client=None) -> None:
    """DOGE's wall of receipts plus factual USASpending status. Never merged.

    The file this writes is also the cache it reads: rows already enriched and
    still fresh are carried over rather than re-fetched.

    An empty result refuses to publish, like the API door's: DOGE's wall only
    grows, ~112 NASA claims stand on it, and an empty NASA set means the feed's
    shape or its agency spelling changed under us. Writing it would blank the
    committed file - and with it the cache the next run reads.
    """
    existing = read_csv(DOGE_CSV, DogeClaimRow, source_districts=True)
    rows = doge.enrich(
        doge.fetch_claims(), client, refresh_days=args.refresh_days, existing=existing
    )
    if not rows:
        raise SystemExit(
            "DOGE returned 0 NASA claims - refusing to blank doge_claims.csv; "
            "a feed schema or agency-name change upstream looks exactly like this"
        )
    _write(DOGE_CSV, rows)


def run_merge(args) -> None:
    """Republish from the committed parts alone - no fetch, no network."""
    merge_step()


def run_daily(args) -> None:
    """What CI runs: DOGE, then the API door, which ends in the merge.

    Both steps talk to the same host, so they share one client - and with it one
    connection pool, one rate limiter and one retry budget for the whole run.
    """
    with api.TrackerClient() as client:
        run_doge(args, client)
        run_api(args, client)


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nasatrack", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    # Shared option groups: `daily` takes both, and each default is written once
    # rather than repeated per subcommand where the two could drift apart.
    lookback = argparse.ArgumentParser(add_help=False)
    lookback.add_argument("--lookback-days", type=int, default=120)
    refresh = argparse.ArgumentParser(add_help=False)
    refresh.add_argument("--refresh-days", type=int, default=14)

    sub.add_parser("api", parents=[lookback], help="USAspending API door, then merge").set_defaults(
        func=run_api
    )

    sub.add_parser(
        "mirror", help="local mirror door + pop changes + fiscal-year counts, then merge"
    ).set_defaults(func=run_mirror)

    sub.add_parser(
        "doge", parents=[refresh], help="DOGE claims with USASpending status"
    ).set_defaults(func=run_doge)

    sub.add_parser("merge", help="republish terminations.csv from the parts").set_defaults(
        func=run_merge
    )

    sub.add_parser(
        "daily", parents=[lookback, refresh], help="doge, api, merge, then geocode"
    ).set_defaults(func=run_daily)

    geo = sub.add_parser("geocode", help="update geographic columns without fetching awards")
    geo.add_argument("--congress", type=int, help="override the sitting Congress")
    mode = geo.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline", action="store_true", help="use facilities and cached points only"
    )
    mode.add_argument("--retry-unresolved", action="store_true", help="retry cached misses")
    mode.add_argument("--award-id", help="refresh one native or generated award ID")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "geocode":
        geography.publish(
            offline=args.offline,
            retry=args.retry_unresolved,
            target=args.award_id,
            congress=args.congress,
            output=OUTPUT_DIR,
        )
        return 0

    # Fetch steps write plain rows. Never leave a partially enriched release behind.
    previous = {p: p.read_bytes() for p in OUTPUT_DIR.glob("*.csv")}
    try:
        if args.func(args) is not False:
            geography.publish(offline=args.command == "merge", output=OUTPUT_DIR)
    except BaseException:
        for path, data in previous.items():
            if not path.exists() or path.read_bytes() != data:
                path.write_bytes(data)
        raise
    return 0
