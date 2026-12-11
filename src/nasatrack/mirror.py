"""Local Postgres USASpending mirror door: termination-candidate and POP-change queries.

The mirror is the full `data_store_api` dump behind USAspending.gov, living on
the operator's LAN: `rpt.transaction_search` alone carries ~236M rows, and NASA
is `awarding_agency_id = 862`. It buys two things the public API cannot give:
a WHERE clause on the FPDS action code, and a regex over transaction
descriptions. It lags the live API by 2-6 weeks, so it is the depth door, never
the recency one - hence the part-file merge in terminations.py.

Local-only by construction: CI has no route to the host and no credentials, so
every entry point here raises `LocalMirrorUnavailableError` rather than
pretending. Both queries bind every condition as a parameter; the vocabulary is
never interpolated into the SQL text.
"""

import os
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

from dotenv import load_dotenv

from nasatrack import criteria
from nasatrack.criteria import Txn
from nasatrack.schema import PopChangeRow

# Map the settings in .env.example to psycopg connection parameters.
POSTGRES_ENV = {
    "user": "POSTGRES_USER",
    "password": "POSTGRES_PASSWORD",
    "dbname": "POSTGRES_DB",
    "host": "POSTGRES_HOST",
    "port": "POSTGRES_PORT",
}

# Keeps a sleeping or unplugged mirror host from hanging the run before any
# statement_timeout gets a chance.
CONNECT_TIMEOUT_S = 10

# Measured on this mirror. Failing loud means failing, not hanging.
TERMINATIONS_TIMEOUT_S = 120
POP_CHANGES_TIMEOUT_S = 600
# The fiscal-year report's candidate scan covers all NASA history since
# FY2010, not the 19-month window TERMINATIONS_TIMEOUT_S was measured on.
FY_HISTORY_TIMEOUT_S = 600


class LocalMirrorUnavailableError(RuntimeError):
    """The optional local mirror could not be reached for this run."""


def _connection_settings() -> dict[str, str]:
    """Resolve one complete configuration without mixing credentials from different hosts."""
    load_dotenv()
    postgres = {param: os.environ.get(name, "") for param, name in POSTGRES_ENV.items()}
    if all(postgres.values()):
        return postgres
    if dsn := os.environ.get("DATABASE_URI"):
        return {"conninfo": dsn}
    legacy = {
        "user": os.environ.get("DB_USER", ""),
        "password": os.environ.get("DB_PASS", ""),
        "dbname": os.environ.get("DB_NAME", ""),
        "host": os.environ.get("DB_HOST") or os.environ.get("DB_URI", ""),
        "port": os.environ.get("DB_PORT", ""),
    }
    return legacy if all(legacy.values()) else {}


def is_configured() -> bool:
    """Whether this machine supplies a complete mirror connection."""
    return bool(_connection_settings())


@contextmanager
def _cursor(statement_timeout_s: int):
    """Yield a dict cursor on the mirror, or raise LocalMirrorUnavailableError.

    Missing credentials, an unreachable host and a failed authentication all
    mean the same thing for this optional LAN-only door: unavailable this run.
    ONLY the connect call is read that way. Everything after it - SQL errors,
    programming errors, and a `statement_timeout` firing - stays fail-loud,
    which is why the query phase sits outside the try: `psycopg.errors.
    QueryCanceled` subclasses OperationalError, so a timed-out query caught
    alongside the connect would report itself as "mirror not available" and exit
    the run 0, publishing yesterday's part as if today's had succeeded.

    The timeout goes as its own execute: psycopg3 uses the extended protocol,
    which accepts exactly one statement per call, so the guard cannot ride along
    in the query string. The interval is our own int constant, never input.
    """
    settings = _connection_settings()
    if not settings:
        missing = ", ".join(name for name in POSTGRES_ENV.values() if not os.environ.get(name))
        raise LocalMirrorUnavailableError(
            f"missing database settings (see .env.example): {missing}; "
            "or set DATABASE_URI, or all of DB_USER/DB_PASS/DB_HOST/DB_PORT/DB_NAME"
        )

    # Imported here, not at module scope, so a CI run that never touches the
    # mirror does not need the driver.
    import psycopg
    from psycopg.rows import dict_row

    try:
        conn = psycopg.connect(**settings, connect_timeout=CONNECT_TIMEOUT_S)
    except psycopg.OperationalError as exc:
        raise LocalMirrorUnavailableError("local USAspending mirror is not accessible") from exc

    with conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SET statement_timeout = '{statement_timeout_s}s'")
        yield cur


# ---------------------------------------------------------------------------
# Query 1: termination candidates, with each candidate award's full in-window
# history alongside them.
# ---------------------------------------------------------------------------

# The `nasa` CTE's action_date bound does double duty: without it Postgres
# cannot use the index on transaction_search and the query degrades into a seq
# scan over ~236M rows.
#
# `candidates` is a coarse prefilter, deliberately wider than the Python
# verdict: the cause/default alternative stays in the pattern so `is_cause`
# owns that definition in one place, and the text arm carries NO is_fpds
# condition because grants terminate in prose and have no action-code field at
# all.
#
# The rejoin is what makes reversal filtering possible in one round trip: an
# award flagged by any single transaction comes back with every in-window
# transaction it has, so `termination_evidence` can see the rescission that followed
# the stop-work order.
#
# `award_search` is the award-level rollup table (PK award_id, same id space as
# transaction_search.award_id); its `description` is the award's current
# summary on USAspending, which the per-transaction descriptions never carry.
# LEFT JOIN, because a missing rollup row must cost a blank cell, not the
# award's whole history. Both queries interpolate this same projection, so the
# two published CSVs cannot drift in what an award's enrichment columns mean -
# the district COALESCE prefers the CURRENT (post-redistricting) code with the
# as-reported one as fallback, which is all the public API has.
AWARD_ROLLUP_COLUMNS_SQL = """COALESCE(aws.description, '') AS award_description,
       COALESCE(aws.recipient_location_address_line1, '') AS recipient_address1,
       COALESCE(aws.recipient_location_address_line2, '') AS recipient_address2,
       COALESCE(aws.recipient_location_city_name, '') AS recipient_city,
       COALESCE(aws.recipient_location_state_code, '') AS recipient_state,
       COALESCE(aws.recipient_location_zip5, '') AS recipient_zip,
       aws.recipient_location_zip4 AS recipient_zip4,
       COALESCE(aws.recipient_location_congressional_code_current,
                aws.recipient_location_congressional_code, '') AS recipient_district,
       COALESCE(aws.pop_city_name, '') AS pop_city,
       COALESCE(aws.pop_state_code, '') AS pop_state,
       COALESCE(aws.pop_zip5, '') AS pop_zip,
       aws.pop_zip4 AS pop_zip4,
       COALESCE(aws.pop_congressional_code_current,
                aws.pop_congressional_code, '') AS pop_district,
       aws.total_obligation AS total_obligated,
       aws.base_and_all_options_value AS total_potential_value"""

SQL_TERMINATION_CANDIDATES = f"""
WITH nasa AS (
    SELECT ts.award_id,
           COALESCE(ts.piid, ts.fain, ts.uri) AS native_award_id,
           ts.generated_unique_award_id,
           ts.transaction_unique_id AS sort_key,
           ts.is_fpds,
           ts.type AS award_type_code,
           ts.action_date,
           COALESCE(ts.action_type, '') AS action_type,
           COALESCE(ts.modification_number, '') AS modification_number,
           COALESCE(ts.transaction_description, '') AS description,
           ts.federal_action_obligation AS amount,
           ts.recipient_name
    FROM rpt.transaction_search ts
    WHERE ts.awarding_agency_id = {criteria.NASA_AGENCY_ID}
      AND ts.action_date >= %(window_start)s
),
candidates AS (
    SELECT award_id
    FROM nasa
    WHERE (is_fpds AND action_type = ANY(%(codes)s))
       OR description ~* %(pattern)s
       OR generated_unique_award_id = ANY(%(tracked_ids)s)
    UNION
    -- An API part can have only a PIID/FAIN. Resolve it within the same
    -- award type, and only where a single mirror award owns that identity.
    SELECT min(n.award_id)
    FROM nasa n
    JOIN unnest(%(native_ids)s::text[], %(native_types)s::text[]) AS tracked(id, kind)
      ON n.native_award_id = tracked.id
     AND tracked.kind = CASE
         WHEN starts_with(n.generated_unique_award_id, 'CONT_IDV_')
           OR starts_with(n.award_type_code, 'IDV_') THEN 'idv'
         WHEN n.is_fpds THEN 'contract' ELSE 'grant' END
    GROUP BY tracked.id, tracked.kind
    HAVING count(DISTINCT n.award_id) = 1
)
SELECT nasa.*,
       {AWARD_ROLLUP_COLUMNS_SQL}
FROM nasa
JOIN candidates USING (award_id)
LEFT JOIN rpt.award_search aws ON aws.award_id = nasa.award_id
ORDER BY nasa.award_id, nasa.action_date, nasa.sort_key
"""


def _location(row, prefix: str) -> criteria.Location:
    """The award's `recipient` or `pop` columns as a `Location`.

    A POP has no address columns (USAspending reports no street address for a
    place of performance), which the `.get` reads render as "".
    """
    return criteria.Location(
        address1=row.get(f"{prefix}_address1") or "",
        address2=row.get(f"{prefix}_address2") or "",
        city=row[f"{prefix}_city"] or "",
        state=row[f"{prefix}_state"] or "",
        zip=row[f"{prefix}_zip"] or "",
        zip4=criteria.zip_extension(row[f"{prefix}_zip"], row.get(f"{prefix}_zip4")),
        district=row[f"{prefix}_district"] or "",
    )


def _decimal(value) -> Decimal | None:
    """A numeric column as a plain Decimal, or None when the column is NULL."""
    return None if value is None else Decimal(str(value))


def txn_from_row(row) -> Txn:
    """One mirror row as a `Txn`, the form both doors' verdicts are reached on."""
    native_id = str(row["native_award_id"] or "").strip()
    generated_id = str(row["generated_unique_award_id"] or "").strip()
    amount = row["amount"]
    return Txn(
        award_key=criteria.award_key(generated_id, native_id),
        award_id=native_id,
        generated_award_id=generated_id,
        award_type=criteria.award_type(
            type_code=row["award_type_code"],
            generated_id=generated_id,
            is_fpds=row["is_fpds"],
        ),
        recipient_name=row["recipient_name"] or "",
        action_date=criteria.as_date(row["action_date"]),
        action_type=criteria.code(row["action_type"]),
        modification_number=row["modification_number"] or "",
        description=row["description"] or "",
        award_description=row["award_description"] or "",
        recipient_location=_location(row, "recipient"),
        pop_location=_location(row, "pop"),
        award_type_code=criteria.code(row["award_type_code"]),
        total_obligated=_decimal(row["total_obligated"]),
        total_potential_value=_decimal(row["total_potential_value"]),
        amount=_decimal(amount),
        source="mirror",
        # SQL broke equal-date ties by transaction ID. The stable Python sort
        # first orders the mods numerically, as it does for the API.
        sort_key=criteria.mod_sort_key(row["modification_number"]),
    )


def fetch_termination_txns(
    *,
    window_start: str = criteria.WINDOW_START_ISO,
    timeout_s: int = TERMINATIONS_TIMEOUT_S,
    tracked_awards=(),
) -> list[Txn]:
    """Every since-`window_start` transaction of every candidate award, oldest first.

    Candidates only - this is the SQL prefilter's output, not a verdict. The
    caller runs `criteria.termination_evidence` over each award's transactions. The
    defaults are the tracking-window door's; the historical fiscal-year report
    passes its own earlier bound and a longer timeout, since the candidate scan
    grows with the window. A previously tracked award is also a candidate so
    its later clearing action can be seen even if no transaction matches the
    signal vocabulary in this snapshot.
    """
    generated_ids = set()
    native_only = set()
    for row in tracked_awards:
        if row.generated_award_id:
            generated_ids.add(row.generated_award_id)
        elif row.award_id:
            native_only.add((row.award_id, row.award_type))
    native_keys = sorted(native_only)
    with _cursor(timeout_s) as cur:
        cur.execute(
            SQL_TERMINATION_CANDIDATES,
            {
                "window_start": window_start,
                "codes": list(criteria.TERMINATION_ACTION_CODES),
                "pattern": criteria.TERMINATION_TEXT_SQL,
                "tracked_ids": sorted(generated_ids),
                "native_ids": [award_id for award_id, _ in native_keys],
                "native_types": [kind for _, kind in native_keys],
            },
        )
        return [txn_from_row(row) for row in cur.fetchall()]


def fetch_termination_verdicts(*, tracked_awards=()) -> tuple[list[Txn], list[Txn]]:
    """Return operative terminations and the latest dated exclusions from the mirror."""
    by_award = criteria.group_by_award(fetch_termination_txns(tracked_awards=tracked_awards))
    accepted, excluded = [], []
    for txns in by_award.values():
        anchor, exclusion = criteria.termination_evidence(txns)
        if anchor:
            accepted.append(anchor)
        if exclusion:
            excluded.append(exclusion)
    return accepted, excluded


def fetch_terminated_awards() -> list[Txn]:
    """The operative termination of every award this door accepts, one per award."""
    return fetch_termination_verdicts()[0]


# ---------------------------------------------------------------------------
# Query 2: period-of-performance pull-backs. A lead sheet, never a verdict, and
# never merged into terminations.csv.
# ---------------------------------------------------------------------------

# First discard awards that could not have had a qualifying reduction, then
# return the dated history of the remaining awards. The SQL date range is a
# coarse bound. Python checks chronology with the same modification ordering
# as the termination queries. Undated transactions still count toward history
# depth and the last-action date.
SQL_POP_CHANGES = f"""
WITH txns AS (
    SELECT ts.award_id,
           COALESCE(ts.piid, ts.fain, ts.uri) AS native_award_id,
           ts.generated_unique_award_id,
           ts.modification_number,
           ts.transaction_unique_id,
           ts.is_fpds,
           ts.type AS award_type_code,
           ts.action_date,
           COALESCE(
               ts.period_of_performance_current_end_date,
               NULLIF(TRIM(ts.ordering_period_end_date), '')::date
           ) AS end_date
    FROM rpt.transaction_search ts
    WHERE ts.awarding_agency_id = {criteria.NASA_AGENCY_ID}
      AND ts.action_date >= '2007-10-01'
),
candidates AS (
    SELECT award_id,
           max(native_award_id) AS native_award_id,
           max(generated_unique_award_id) AS generated_unique_award_id,
           max(award_type_code) AS award_type_code,
           bool_or(is_fpds) AS is_fpds,
           max(end_date) AS max_end_date,
           max(action_date) AS last_action_date,
           count(*) AS transaction_count
    FROM txns
    GROUP BY award_id
    HAVING max(end_date) - min(end_date) FILTER (
        WHERE action_date >= %(window_start)s AND end_date >= %(window_start)s
    ) > %(min_days)s
),
histories AS (
    SELECT t.award_id,
           json_agg(json_build_array(t.action_date, t.modification_number,
                                     t.transaction_unique_id, t.end_date)) AS dated_history
    FROM txns t
    JOIN candidates USING (award_id)
    WHERE t.end_date IS NOT NULL
    GROUP BY t.award_id
)
SELECT candidates.*,
       COALESCE(aws.recipient_name, '') AS recipient_name,
       {AWARD_ROLLUP_COLUMNS_SQL},
       histories.dated_history
FROM candidates
JOIN histories USING (award_id)
LEFT JOIN rpt.award_search aws ON aws.award_id = candidates.award_id
"""


def _pop_reduction(history):
    """The standing net reduction since the window opened, with the action that cut it."""
    ordered = sorted(
        (date.fromisoformat(day), criteria.mod_sort_key(mod), key or "", date.fromisoformat(end))
        for day, mod, key, end in history
    )
    original = current = peak = ordered[0][-1]
    last_shortened = None
    for day, _, _, end in ordered:
        if day < criteria.WINDOW_START:
            # The last known date before the window is the opening baseline.
            peak = end
        else:
            peak = max(peak, end)
            if end < current:
                last_shortened = day
        current = end
    days_shortened = (peak - current).days
    if current < criteria.WINDOW_START or days_shortened <= criteria.SHORTENING_MIN_DAYS:
        return None
    return original, peak, current, days_shortened, last_shortened


def fetch_pop_changes() -> list[PopChangeRow]:
    """Awards whose period of performance was pulled back, longest pull-back first."""
    with _cursor(POP_CHANGES_TIMEOUT_S) as cur:
        cur.execute(
            SQL_POP_CHANGES,
            {
                "window_start": criteria.WINDOW_START_ISO,
                "min_days": criteria.SHORTENING_MIN_DAYS,
            },
        )
        leads = []
        for row in cur:
            reduction = _pop_reduction(row["dated_history"])
            if reduction is None:
                continue
            original, peak, current, days_shortened, last_shortened = reduction
            leads.append(
                PopChangeRow(
                    award_id=str(row["native_award_id"] or "").strip(),
                    generated_award_id=str(row["generated_unique_award_id"] or "").strip(),
                    award_type=criteria.award_type(
                        type_code=row["award_type_code"],
                        generated_id=row["generated_unique_award_id"],
                        is_fpds=row["is_fpds"],
                    ),
                    recipient_name=row["recipient_name"] or "",
                    award_type_code=criteria.code(row["award_type_code"]),
                    award_description=row["award_description"] or "",
                    recipient_address1=row["recipient_address1"] or "",
                    recipient_address2=row["recipient_address2"] or "",
                    recipient_city=row["recipient_city"] or "",
                    recipient_state=row["recipient_state"] or "",
                    recipient_zip=row["recipient_zip"] or "",
                    recipient_zip4=criteria.zip_extension(
                        row["recipient_zip"], row.get("recipient_zip4")
                    ),
                    recipient_district=row["recipient_district"] or "",
                    pop_city=row["pop_city"] or "",
                    pop_state=row["pop_state"] or "",
                    pop_zip=row["pop_zip"] or "",
                    pop_zip4=criteria.zip_extension(row["pop_zip"], row.get("pop_zip4")),
                    pop_district=row["pop_district"] or "",
                    total_obligated=_decimal(row["total_obligated"]),
                    total_potential_value=_decimal(row["total_potential_value"]),
                    original_end_date=original,
                    max_end_date=criteria.as_date(row["max_end_date"]),
                    window_peak_end_date=peak,
                    current_end_date=current,
                    days_shortened=days_shortened,
                    last_shortened_date=last_shortened,
                    last_action_date=criteria.as_date(row["last_action_date"]),
                    transaction_count=int(row["transaction_count"]),
                )
            )
        return sorted(leads, key=lambda r: (-r.days_shortened, r.generated_award_id, r.award_id))
