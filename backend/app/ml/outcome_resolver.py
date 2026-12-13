"""Derive ML labels from ordered canonical signal lifecycle events."""

def derive_outcomes(events):
    t1 = "PENDING"
    t2 = "PENDING"
    decisive_times = []

    for event in events:
        status = str(event.to_status).upper()

        if status in {"T1_HIT", "T2_HIT"} and t1 == "PENDING":
            t1 = "HIT"
            decisive_times.append(event.created_at)

        if status == "T2_HIT" and t2 == "PENDING":
            t2 = "HIT"
            decisive_times.append(event.created_at)

        elif status == "SL_HIT":
            if t1 == "PENDING":
                t1 = "MISS"
                decisive_times.append(event.created_at)
            if t2 == "PENDING":
                t2 = "MISS"
                decisive_times.append(event.created_at)

        elif status in {"EXPIRED", "CANCELLED"}:
            if t1 == "PENDING":
                t1 = "CENSORED"
                decisive_times.append(event.created_at)
            if t2 == "PENDING":
                t2 = "CENSORED"
                decisive_times.append(event.created_at)

        elif status == "REJECTED":
            if t1 == "PENDING":
                t1 = "NOT_ELIGIBLE"
                decisive_times.append(event.created_at)
            if t2 == "PENDING":
                t2 = "NOT_ELIGIBLE"
                decisive_times.append(event.created_at)

    if t1 == "NOT_ELIGIBLE" and t2 == "NOT_ELIGIBLE":
        resolution = "NOT_ELIGIBLE"
    elif t1 in {"HIT", "MISS"} and t2 in {"HIT", "MISS"}:
        resolution = "RESOLVED"
    elif "CENSORED" in {t1, t2}:
        resolution = "CENSORED"
    else:
        resolution = "UNRESOLVED"

    return {
        "t1_outcome": t1,
        "t2_outcome": t2,
        "resolution_status": resolution,
        "resolved_at": decisive_times[-1] if decisive_times else None,
        "evidence_event_ids": [str(e.id) for e in events],
    }
