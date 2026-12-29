"""Pure integer arithmetic for the stock cost ledger.

This module deliberately has no database or HTTP dependencies. It is the
calculation layer used by the event-ledger migration and its tests.
"""

from datetime import datetime, timezone


def round_half_up_ratio(numerator: int, denominator: int) -> int:
    """Round a non-negative integer ratio to nearest integer, ties upward."""
    numerator = int(numerator)
    denominator = int(denominator)
    if numerator < 0:
        raise ValueError("numerator must be non-negative")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return (2 * numerator + denominator) // (2 * denominator)


def issue_cost_split(
    known_qty_milli: int,
    known_cost_kop: int,
    unknown_qty_milli: int,
    issue_qty_milli: int,
) -> dict:
    """Consume unknown legacy quantity first, then value known quantity at moving average.

    Unknown and known pools remain separate. The returned known cost is the
    exact rounded cost removed from the known pool; the final issue of that
    pool receives its entire remaining value to avoid stranded kopecks.
    """
    known_qty = int(known_qty_milli)
    known_cost = int(known_cost_kop)
    unknown_qty = int(unknown_qty_milli)
    issue_qty = int(issue_qty_milli)
    if min(known_qty, known_cost, unknown_qty) < 0 or issue_qty <= 0:
        raise ValueError("stock quantities and cost must be non-negative; issue quantity must be positive")
    if known_qty == 0 and known_cost != 0:
        raise ValueError("known cost cannot exist without known quantity")
    if issue_qty > known_qty + unknown_qty:
        raise ValueError("issue exceeds total stock")

    unknown_issued = min(issue_qty, unknown_qty)
    known_issued = issue_qty - unknown_issued
    if known_issued == 0:
        cost_issued = 0
    elif known_issued == known_qty:
        cost_issued = known_cost
    else:
        cost_issued = round_half_up_ratio(known_cost * known_issued, known_qty)

    return {
        "unknown_qty_milli": unknown_issued,
        "known_qty_milli": known_issued,
        "cost_total_kop": cost_issued,
        "remaining_unknown_qty_milli": unknown_qty - unknown_issued,
        "remaining_known_qty_milli": known_qty - known_issued,
        "remaining_known_cost_kop": known_cost - cost_issued,
    }


def allocate_return_cost(
    issue_qty_milli: int,
    issue_unknown_qty_milli: int,
    issue_known_qty_milli: int,
    issue_cost_kop: int,
    already_returned_qty_milli: int,
    already_returned_unknown_qty_milli: int,
    already_returned_known_qty_milli: int,
    already_returned_cost_kop: int,
    return_qty_milli: int,
) -> dict:
    """Allocate a partial return back to the original issue's known/unknown split.

    Cumulative rounding is used, and the final return receives every remaining
    thousandth and kopeck. Unknown quantity is never assigned an invented cost.
    """
    values = [
        issue_qty_milli, issue_unknown_qty_milli, issue_known_qty_milli,
        issue_cost_kop, already_returned_qty_milli,
        already_returned_unknown_qty_milli, already_returned_known_qty_milli,
        already_returned_cost_kop, return_qty_milli,
    ]
    (
        issue_qty, issue_unknown, issue_known, issue_cost, returned_before,
        returned_unknown_before, returned_known_before, returned_cost_before,
        return_qty,
    ) = map(int, values)
    if min(issue_qty, issue_unknown, issue_known, issue_cost, returned_before,
           returned_unknown_before, returned_known_before, returned_cost_before) < 0:
        raise ValueError("issue and returned values must be non-negative")
    if issue_qty <= 0 or return_qty <= 0:
        raise ValueError("issue and return quantities must be positive")
    if issue_unknown + issue_known != issue_qty:
        raise ValueError("known and unknown issue quantities must equal issue quantity")
    if returned_before != returned_unknown_before + returned_known_before:
        raise ValueError("previous returned quantity split is inconsistent")
    if returned_before + return_qty > issue_qty:
        raise ValueError("returns exceed original issue")
    if returned_unknown_before > issue_unknown or returned_known_before > issue_known:
        raise ValueError("previous returns exceed original issue split")
    if returned_cost_before > issue_cost:
        raise ValueError("previous returned cost exceeds original issue cost")
    if issue_known == 0 and issue_cost != 0:
        raise ValueError("known cost cannot exist without known issued quantity")

    expected_unknown_before = (
        issue_unknown if returned_before == issue_qty
        else round_half_up_ratio(issue_unknown * returned_before, issue_qty)
    )
    expected_known_before = returned_before - expected_unknown_before
    if (returned_unknown_before, returned_known_before) != (
        expected_unknown_before, expected_known_before
    ):
        raise ValueError("previous return quantity split is inconsistent with original issue")
    expected_cost_before = (
        0 if expected_known_before == 0
        else issue_cost if expected_known_before == issue_known
        else round_half_up_ratio(issue_cost * expected_known_before, issue_known)
    )
    if returned_cost_before != expected_cost_before:
        raise ValueError("previous returned cost is inconsistent with original issue")

    returned_after = returned_before + return_qty
    cumulative_unknown = (
        issue_unknown if returned_after == issue_qty
        else round_half_up_ratio(issue_unknown * returned_after, issue_qty)
    )
    cumulative_known = returned_after - cumulative_unknown
    unknown_delta = cumulative_unknown - returned_unknown_before
    known_delta = cumulative_known - returned_known_before

    if known_delta < 0 or unknown_delta < 0 or cumulative_known > issue_known:
        raise ValueError("return allocation is inconsistent with original issue")
    if cumulative_known == 0:
        cumulative_cost = 0
    elif cumulative_known == issue_known:
        cumulative_cost = issue_cost
    else:
        cumulative_cost = round_half_up_ratio(issue_cost * cumulative_known, issue_known)
    cost_delta = cumulative_cost - returned_cost_before
    if cost_delta < 0:
        raise ValueError("returned cost cannot decrease")

    return {
        "qty_milli": return_qty,
        "unknown_qty_milli": unknown_delta,
        "known_qty_milli": known_delta,
        "cost_total_kop": cost_delta,
        "cumulative_returned_cost_kop": cumulative_cost,
    }

def replay_cost_events(events) -> dict:
    """Replay append-only signed deltas into separate known and unknown stock pools.

    Each event must contain:
      * effective_at: ISO-like sortable timestamp;
      * event_seq (or id): stable tie-breaker within the same timestamp;
      * qty_delta_milli: signed physical quantity delta;
      * unknown_qty_delta_milli: signed delta of quantity whose cost is unknown;
      * cost_delta_kop: signed known-pool cost delta, or None only when the
        event changes unknown quantity without changing known-pool value.

    The caller supplies events for one material. This function intentionally
    does not query or infer historical data.
    """
    normalized = []
    seen = set()
    for event in events:
        item = dict(event)
        if "effective_at" not in item:
            raise ValueError("each cost event requires effective_at")
        sequence = item.get("event_seq", item.get("id"))
        if sequence is None:
            raise ValueError("each cost event requires event_seq or id")
        sequence = int(sequence)
        if sequence in seen:
            raise ValueError("event sequence must be unique for one material")
        seen.add(sequence)
        qty_delta = int(item["qty_delta_milli"])
        unknown_delta = int(item["unknown_qty_delta_milli"])
        cost_delta = item.get("cost_delta_kop")
        if cost_delta is not None:
            cost_delta = int(cost_delta)
        known_delta = qty_delta - unknown_delta
        if abs(unknown_delta) > abs(qty_delta) and qty_delta != 0:
            raise ValueError("unknown quantity delta cannot exceed total quantity delta")
        if qty_delta == 0 and unknown_delta != 0:
            raise ValueError("unknown quantity cannot change without physical quantity")
        if (qty_delta > 0 and unknown_delta < 0) or (qty_delta < 0 and unknown_delta > 0):
            raise ValueError("unknown and total quantity deltas must have the same direction")
        if cost_delta is None and known_delta != 0:
            raise ValueError("unknown cost event cannot also change known quantity")
        if cost_delta is not None and cost_delta < 0 and known_delta > 0:
            raise ValueError("positive known quantity cannot have negative cost delta")
        if cost_delta is not None and cost_delta > 0 and known_delta < 0:
            raise ValueError("negative known quantity cannot have positive cost delta")
        effective_at = str(item["effective_at"])
        try:
            parsed_at = datetime.fromisoformat(effective_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("effective_at must be a valid ISO-8601 timestamp") from exc
        if parsed_at.tzinfo is None:
            raise ValueError("effective_at must include a timezone")
        normalized.append((parsed_at.astimezone(timezone.utc), sequence, qty_delta,
                           unknown_delta, known_delta, cost_delta, effective_at))

    normalized.sort(key=lambda row: (row[0], row[1]))
    known_qty = 0
    known_cost = 0
    unknown_qty = 0
    history = []
    for parsed_at, sequence, qty_delta, unknown_delta, known_delta, cost_delta, effective_at in normalized:
        known_qty += known_delta
        unknown_qty += unknown_delta
        if cost_delta is not None:
            known_cost += cost_delta
        if known_qty < 0 or unknown_qty < 0 or known_cost < 0:
            raise ValueError(f"cost event {sequence} creates a negative stock pool")
        if known_qty == 0 and known_cost != 0:
            raise ValueError(f"cost event {sequence} leaves value without known quantity")
        history.append({
            "event_seq": sequence,
            "effective_at": effective_at,
            "known_qty_milli": known_qty,
            "unknown_qty_milli": unknown_qty,
            "known_cost_kop": known_cost,
            "total_qty_milli": known_qty + unknown_qty,
        })
    return {
        "known_qty_milli": known_qty,
        "unknown_qty_milli": unknown_qty,
        "known_cost_kop": known_cost,
        "total_qty_milli": known_qty + unknown_qty,
        "history": history,
    }
