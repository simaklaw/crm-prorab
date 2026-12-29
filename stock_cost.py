"""Pure integer arithmetic for the stock cost ledger.

This module deliberately has no database or HTTP dependencies. It is the
calculation layer used by the event-ledger migration and its tests.
"""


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
