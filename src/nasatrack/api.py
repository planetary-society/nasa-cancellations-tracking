"""USASpending API door: keyword sweep over contracts/idvs/grants plus a bounded code sweep.

The code and keyword sweeps identify candidates. Exact-ID searches retrieve
the histories of those candidates and previously tracked awards, including
modifications that clear a termination. The shared criteria adjudicate them.

Nothing here writes files or prints; `cli.py` owns both.
"""

import contextlib
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from itertools import chain

from usaspending import USASpendingClient
from usaspending.models import get_award_group

from .criteria import (
    API_KEYWORDS,
    EMPTY_LOCATION,
    NASA_TOPTIER,
    WINDOW_START,
    Location,
    Txn,
    as_date,
    award_key,
    award_type,
    exclusion_reason,
    has_termination_code,
    is_explicit_termination,
    mod_sort_key,
    termination_evidence,
    zip_extension,
)
from .criteria import (
    code as criteria_code,
)

PAGE_SIZE = 100
# Keep exact-ID filters small on both count and paginated search requests.
AWARD_ID_BATCH_SIZE = 50


def _award_id_batches(ids):
    ordered = sorted(set(ids))
    for start in range(0, len(ordered), AWARD_ID_BATCH_SIZE):
        yield ordered[start : start + AWARD_ID_BATCH_SIZE]


class IncompleteSweepError(RuntimeError):
    """A paginated sweep returned fewer rows than the server says exist."""


class TrackerClient(USASpendingClient):
    """Pace requests across the run and retry a transiently forbidden search page once."""

    def __init__(self):
        super().__init__()
        # The ORM's default sliding window allows an initial burst of 1,000 requests.
        # Space attempts out while respecting a stricter configured average.
        limiter = self.rate_limiter
        limiter.period = max(0.5, limiter.period / limiter.max_calls)
        limiter.max_calls = 1

    def _send_request(self, method, url, **kwargs):
        response = super()._send_request(method, url, **kwargs)
        transaction_search = url.endswith(
            ("/search/spending_by_transaction_count/", "/search/spending_by_transaction/")
        )
        if response.status_code != 403 or method.upper() != "POST" or not transaction_search:
            return response
        delay = 30
        hint = response.headers.get("Retry-After", "").strip()
        if hint.isdecimal():
            delay = max(delay, int(hint))
        elif hint:
            with contextlib.suppress(ValueError, OverflowError):
                delay = max(delay, parsedate_to_datetime(hint).timestamp() - time.time())
        # Leave a longer server-requested cooldown for the next run.
        if delay > 120:
            return response
        response.close()
        logging.getLogger(__name__).warning(
            "HTTP 403 on %s. Retrying the same request once in %.0fs.", url, delay
        )
        time.sleep(delay)
        return super()._send_request(method, url, **kwargs)


def _all_rows(query, expected: int):
    """Every row of a query, sorted for stable pagination and count-checked.

    Both guards exist because a multi-hundred-page crawl once silently lost
    rows: without a sort, the backend's page boundaries drift between requests,
    and F-coded transactions fell through the cracks (found in a 120-day sweep,
    missing from the same sweep at 600 days). The sort pins the page order; the
    count check turns any remaining loss into a failed run instead of a
    silently short publication.

    `expected` is the server's count for the same filters before sorting.
    """
    # The sort key must be HIGH-CARDINALITY: rows sharing a sort value form one
    # tie block whose internal order the backend's replicas do not agree on, so
    # a tie block spanning several pages can drop a row at a page boundary
    # while the total count stays right. Sorted by action_date, a single day is
    # one ~700-row block and an F-coded row went reproducibly missing; sorted
    # by award id, ties are one award's handful of mods and the same crawl came
    # back complete and stable.
    ordered = query.order_by("award_id", "asc")
    rows = ordered.all()
    if len(rows) != expected:
        raise IncompleteSweepError(f"sweep returned {len(rows)} rows, server reports {expected}")
    return rows


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _procurement(client, start: str, end: str):
    """NASA contract + IDV transactions in [start, end].

    TransactionsSearch accepts mixed award categories, so awards, delivery
    orders and their IDV/BPA vehicles come back in one result set.
    """
    return (
        client.transactions.search()
        .contracts()
        .idvs()
        .agency(NASA_TOPTIER)
        .time_period(start, end)
        .page_size(PAGE_SIZE)
    )


def _assistance(client, start: str, end: str):
    """NASA grant transactions in [start, end]."""
    return (
        client.transactions.search()
        .grants()
        .agency(NASA_TOPTIER)
        .time_period(start, end)
        .page_size(PAGE_SIZE)
    )


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def _award_type(row, generated_award_id: str, default: str) -> str:
    """contract | idv | grant for one row.

    Global search rows report the award type as a description string ("Delivery
    Order", "BPA Blanket Purchase Agreement"); award-scoped rows report neither,
    hence the per-sweep default.

    On the FPDS side the generated award id has the last word: an IDV vehicle's
    own transactions do not reliably carry a type the ORM's grouping recognises,
    and falling to the "contract" default would split one award across the two
    doors - the mirror types the same rows through `criteria.award_type`'s
    CONT_IDV_ rule, and the award-description search files IDVs under a
    different category than contracts.
    """
    category = get_award_group(row.type or "") or get_award_group(row.award_type or "") or default
    if category == "idv" and not generated_award_id:
        return "idv"
    return award_type(generated_id=generated_award_id, is_fpds=category != "grant")


def orm_txn(
    row,
    *,
    award_key: str,
    award_id: str,
    generated_award_id: str,
    award_type: str,
) -> Txn:
    """One ORM transaction as a `Txn`, with award identity supplied by the caller.

    Every ORM row in this project - both sweeps here and the DOGE enrichment -
    is mapped here, so the ORM's attribute names are read in exactly one place.
    """
    return Txn(
        award_key=award_key,
        award_id=award_id,
        generated_award_id=generated_award_id,
        award_type=award_type,
        recipient_name=row.recipient_name or "",
        action_date=as_date(row.action_date),
        action_type=criteria_code(row.action_type),
        modification_number=row.modification_number or "",
        description=row.transaction_description or "",
        amount=row.federal_action_obligation,
        source="api",
        # Mod numbers order the transactions of one award within a single
        # action_date, which is where reversals and re-terminations collide.
        # Padded, because the sort is textual and mod 10 follows mod 9.
        sort_key=mod_sort_key(row.modification_number),
    )


def _from_search(row, default_award_type: str) -> Txn:
    """One global-search row as a `Txn`, taking its award identity from the row."""
    award_id = (row.award_identifier or "").strip()
    generated_award_id = (row.generated_unique_award_id or "").strip()
    return orm_txn(
        row,
        award_key=award_key(generated_award_id, award_id),
        award_id=award_id,
        generated_award_id=generated_award_id,
        award_type=_award_type(row, generated_award_id, default_award_type),
    )


# ---------------------------------------------------------------------------
# The two sweeps
# ---------------------------------------------------------------------------


# The transaction search sits on an Elasticsearch index whose result window
# caps a crawl at 10,000 rows - page 101 at size 100 simply does not exist, and
# a 578-day sweep once came back 10,000 of 36,720. Chunks are split while the
# server-reported count exceeds this, held under the hard cap so a row landing
# mid-crawl cannot push a chunk over it.
ES_RESULT_WINDOW_SAFE = 9_500


def _chunked_rows(make_query, start: date, end: date) -> list:
    """Every row of [start, end], bisecting until each chunk fits the ES window."""
    query = make_query(start.isoformat(), end.isoformat())
    expected = query.count()
    if expected <= ES_RESULT_WINDOW_SAFE:
        return _all_rows(query, expected)
    if start == end:
        raise IncompleteSweepError(f"{start}: {expected} rows on one day exceeds the ES window")
    mid = start + (end - start) / 2
    return _chunked_rows(make_query, start, mid) + _chunked_rows(
        make_query, mid + timedelta(days=1), end
    )


def _keyword_sweep(client, start: date, end: date) -> list[Txn]:
    """Every transaction matching any API keyword, over the full window.

    The whole vocabulary goes into ONE `keywords()` call per category: the API
    OR-combines the terms server-side, so the sweep costs one paginated request
    per category rather than one per keyword.

    It goes through the chunker like the code sweep does. The window is anchored
    at the administration's start and grows by a day every day, so a keyword
    result set that fits the ES window today will not fit it forever - and an
    unchunked sweep would then fail the job permanently.

    Grants are NEW coverage on this door. They replace the two dropped sources
    (NASA Grants and NPDV): FABS has no termination action code, so an
    assistance termination is only ever visible as language, and the
    grant/coop-agreement awards NPDV used to catch carry explicit "TERMINATION
    FOR CONVENIENCE AGREEMENT" text this sweep now sees.
    """
    rows = [
        _from_search(row, "contract")
        for row in _chunked_rows(
            lambda s, e: _procurement(client, s, e).keywords(*API_KEYWORDS), start, end
        )
    ]
    rows += [
        _from_search(row, "grant")
        for row in _chunked_rows(
            lambda s, e: _assistance(client, s, e).keywords(*API_KEYWORDS), start, end
        )
    ]
    return rows


def _code_sweep(client, start: date, end: date) -> list[Txn]:
    """Transactions carrying an F/N action code, over a bounded recent window.

    USAspending has no server-side filter for the reason-for-modification code,
    so every NASA procurement transaction in the window is fetched - in
    ES-window-sized time chunks - and filtered here. That is why the window is
    bounded by `--lookback-days` rather than running back to the window start;
    the mirror door covers the full window on its ~monthly runs.

    Contracts and IDVs only: FABS records carry no action code at all, so a
    grant pass here would fetch every NASA grant transaction to match nothing.
    """
    return [
        txn
        for txn in (
            _from_search(row, "contract")
            for row in _chunked_rows(lambda s, e: _procurement(client, s, e), start, end)
        )
        if has_termination_code(txn)
    ]


def _follow_up(client, candidates, end: date) -> list[Txn]:
    """Read the candidates' histories from the earliest dated evidence through `end`.

    The API accepts an exact list of native PIIDs/FAINs. Batch them into
    procurement and assistance searches and split date ranges when the result
    count would exceed the search endpoint's pagination limit.
    """
    if not candidates:
        return []
    start = max(WINDOW_START, min(row.action_date or WINDOW_START for row in candidates))
    histories = []
    scopes = ((_procurement, ("contract", "idv")), (_assistance, ("grant",)))
    for search, award_types in scopes:
        ids = (row.award_id for row in candidates if row.award_id and row.award_type in award_types)
        for batch in _award_id_batches(ids):
            rows = _chunked_rows(
                lambda s, e, search=search, batch=batch: search(client, s, e).award_ids(*batch),
                start,
                end,
            )
            histories.extend(_from_search(row, award_types[0]) for row in rows)
    return histories


def _candidate_histories(candidates, transactions) -> list[list[Txn]]:
    """Collect API evidence for each requested award, resolving missing generated IDs.

    The API searches by PIID/FAIN, so a response can contain other awards with
    that identifier. Include those identities when checking uniqueness, even
    when the corresponding award did not appear in the original sweep.
    """
    generated = defaultdict(set)
    for row in chain(candidates, transactions):
        if row.award_id and row.generated_award_id:
            generated[row.award_id, row.award_type == "grant"].add(row.generated_award_id)

    def resolve(row):
        if row.generated_award_id:
            return row.generated_award_id
        matching = generated[row.award_id, row.award_type == "grant"]
        if len(matching) > 1 or not row.award_id:
            return None
        return next(iter(matching), award_key("", row.award_id))

    histories = {
        (row.award_type == "grant", key): []
        for row in candidates
        if (key := resolve(row)) is not None
    }
    for txn in transactions:
        key = resolve(txn)
        identity = txn.award_type == "grant", key
        if identity not in histories:
            continue
        if key != txn.award_key:
            txn = replace(
                txn,
                award_key=key,
                generated_award_id=key,
                award_type=award_type(generated_id=key, is_fpds=txn.award_type != "grant"),
            )
        histories[identity].append(txn)
    return list(histories.values())


# ---------------------------------------------------------------------------
# Award-level enrichment
# ---------------------------------------------------------------------------

# The award search accepts exactly one award-type category per request, and
# these are the builder methods that select each of ours.
_AWARD_SEARCH_SCOPE = {"contract": "contracts", "idv": "idvs", "grant": "grants"}


def location_from_payload(data) -> Location:
    """A USAspending location object as a `Location`.

    The same key set appears in the award search's "Recipient Location" and
    "Primary Place of Performance" fields and in the award detail endpoint's
    `recipient.location` and `place_of_performance` objects, so every door that
    reads a location off the wire reads it here. A POP object simply has no
    address_line keys, which is how its address fields come out "".
    """
    data = data or {}
    return Location(
        address1=str(data.get("address_line1") or ""),
        address2=str(data.get("address_line2") or ""),
        city=str(data.get("city_name") or ""),
        state=str(data.get("state_code") or ""),
        zip=str(data.get("zip5") or ""),
        zip4=zip_extension(str(data.get("zip5") or ""), data.get("zip4")),
        # The public API's only district field is the as-reported code; the
        # current (post-redistricting) code exists only in the mirror's tables.
        district=str(data.get("congressional_code") or ""),
    )


@dataclass(frozen=True, slots=True)
class AwardDetails:
    """The award-level enrichment one award search row carries.

    Field names deliberately match `Txn`'s, so attaching is a mechanical copy.
    """

    award_description: str = ""
    recipient_location: Location = EMPTY_LOCATION
    pop_location: Location = EMPTY_LOCATION
    award_type_code: str = ""  # the explicit USAspending code ("A", "IDV_C", "02", ...)
    total_obligated: Decimal | None = None
    total_potential_value: Decimal | None = None


def award_details_from_award(award) -> AwardDetails:
    """One ORM award record's enrichment fields, however the award was found.

    Search results and `find_by_award_id` lookups carry the same field set, so
    every door that turns an award record into published enrichment - the
    terminations door here, the DOGE door in doge.py - maps it in exactly one
    place. The raw search fields are used rather than the ORM's accessors,
    which title-case the text away from what the mirror door publishes.
    """
    return AwardDetails(
        award_description=str(award.get_value(["Description", "description"]) or ""),
        recipient_location=location_from_payload(award.get_value(["Recipient Location"])),
        pop_location=location_from_payload(award.get_value(["Primary Place of Performance"])),
        # "Award Amount" rides on the search row, so this is free.
        total_obligated=award.total_obligation,
        # The type code and the potential value live only on the award detail
        # record: ONE lazy GET per award serves both (the ORM caches the detail
        # payload after the first access). Grants come back with a null
        # potential value - FABS has no such concept - a blank cell.
        award_type_code=criteria_code(award.type),
        total_potential_value=award.base_and_all_options,
    )


def _award_details(client, txns) -> dict[tuple[str, str], AwardDetails]:
    """Award-level description and locations for these transactions' awards.

    A transaction row only ever carries its own fields; the award's current
    summary and locations live on the award record, and the award search
    returns them as standard search fields. `award_ids` batches the native IDs
    within each award-type category. The agency filter scopes the results to
    NASA. Orders under different parent
    awards can still share a PIID. Match generated IDs when present, and allow
    a missing ID to resolve by PIID only when both sides identify one award.

    This is enrichment, never detection: an award the search fails to return is
    a blank, visible cell that heals on a later run, so unlike the sweeps there
    is no completeness guard to fail the run over.
    """
    details: dict[tuple[str, str], AwardDetails] = {}
    for category, scope in _AWARD_SEARCH_SCOPE.items():
        requested = defaultdict(list)
        for txn in txns:
            if txn.award_id and txn.award_type == category:
                requested[txn.award_id].append(txn)
        by_generated = {}
        by_native = defaultdict(list)
        for batch in _award_id_batches(requested):
            query = (
                getattr(client.awards.search(), scope)()
                .agency(NASA_TOPTIER)
                .award_ids(*batch)
                .page_size(PAGE_SIZE)
                .order_by("Award ID", "asc")
            )
            for award in query.all():
                native = award.get_value(["Award ID"])
                generated = award.get_value(["generated_unique_award_id", "generated_internal_id"])
                if generated:
                    by_generated[generated] = award
                by_native[native].append((generated, award))
        for native, awards in requested.items():
            matches = by_native[native]
            for txn in awards:
                award = by_generated.get(txn.generated_award_id)
                # One award may contribute several rows (an anchor and its exclusion).
                if award is None and len({t.award_key for t in awards}) == len(matches) == 1:
                    key, candidate = matches[0]
                    if not key or not txn.generated_award_id:
                        award = candidate
                if award is not None:
                    details[category, txn.award_key] = award_details_from_award(award)
    return details


def _with_award_details(client, txns) -> list[Txn]:
    """These transactions with their awards' enrichment fields attached."""
    details = _award_details(client, txns)

    def enriched(txn: Txn) -> Txn:
        found = details.get((txn.award_type, txn.award_key), AwardDetails())
        return replace(
            txn,
            award_description=found.award_description,
            recipient_location=found.recipient_location,
            pop_location=found.pop_location,
            award_type_code=found.award_type_code,
            total_obligated=found.total_obligated,
            total_potential_value=found.total_potential_value,
        )

    return [enriched(txn) for txn in txns]


# ---------------------------------------------------------------------------
# The door
# ---------------------------------------------------------------------------


def fetch_termination_verdicts(
    client=None, *, lookback_days: int = 120, today=None, tracked_awards=()
) -> tuple[list[Txn], list[Txn]]:
    """Return accepted terminations and the latest clearing action for each award.

    Args:
        client: an ORM client, or None to build one. Passing one keeps tests offline.
        lookback_days: how far back the action-code sweep reads.
        today: the window's end, defaulting to the current date.
        tracked_awards: published part rows whose histories should also be checked.
            Their identities select API transactions. Only records returned by the API
            supply evidence for this door.
    """
    today = as_date(today) or date.today()
    with contextlib.ExitStack() as stack:
        # The ORM client brings its own retry handler and rate limiter (3
        # retries, 10s base delay, exponential backoff) and leaves response
        # caching off by default, so a daily run always sees fresh data.
        client = client or stack.enter_context(TrackerClient())

        rows = _keyword_sweep(client, WINDOW_START, today)
        # The bounded sweep never reaches back before the window opened.
        code_start = max(WINDOW_START, today - timedelta(days=lookback_days))
        rows += _code_sweep(client, code_start, today)

        candidates = list(tracked_awards)
        candidates.extend(
            txn for txn in rows if is_explicit_termination(txn) or exclusion_reason(txn)
        )
        rows.extend(_follow_up(client, candidates, today))

        accepted = []
        cleared = []
        for history in _candidate_histories(candidates, rows):
            anchor, clearing_action = termination_evidence(history)
            if anchor is not None:
                accepted.append(anchor)
            if clearing_action is not None:
                cleared.append(clearing_action)
        # Exclusions are published in the part file too, so enrich them in the
        # same batched award search as the anchors.
        enriched = _with_award_details(client, accepted + cleared)
        return enriched[: len(accepted)], enriched[len(accepted) :]


def fetch_terminations(client=None, *, lookback_days: int = 120, today=None) -> list[Txn]:
    """Accepted terminations from the USAspending API, one transaction per award."""
    accepted, _ = fetch_termination_verdicts(client, lookback_days=lookback_days, today=today)
    return accepted
