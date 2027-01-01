"""A trip as shown to users: titles, status, delay.

Shared by train_trips.py, which collects the trips, and train_web.py, which
serves them from Redis.
"""

LONG_DISTANCE = {"HIGH_SPEED_TRAIN", "INTERCITY_TRAIN", "INTER_REGIONAL_TRAIN"}
HIDDEN = {"stops", "seen", "route", "counted", "revision"}


def planned_time(stop):
    return stop["dep_planned"] or stop["arr_planned"] or 0


def best(stop, kind):
    """Expected time of an arrival or departure, None if cancelled."""
    if stop[f"{kind}_cancelled"]:
        return None
    return stop[kind] or stop[f"{kind}_planned"]


def arrives(stop):
    return best(stop, "arr") or best(stop, "dep")


def departs(stop):
    return best(stop, "dep") or best(stop, "arr")


def current_delay(last, following, at_stop):
    """Delay in seconds from the nearest real-time value, None without one."""
    order = [(following, "arr"), (following, "dep")]
    previous = [(last, "dep"), (last, "arr")]
    order = previous[:1] + order + previous[1:] if at_stop else order + previous
    for stop, kind in order:
        if stop and stop[kind] and stop[f"{kind}_planned"]:
            return stop[kind] - stop[f"{kind}_planned"]
    return None


def current_messages(stops, now):
    """(reasons for the delay, other notices) at the stops ahead.

    Messages of passed stops are no longer updated. The reasons are those of
    the nearest stop that has any.
    """
    ahead = [s for s in stops if (arrives(s) or planned_time(s)) > now]
    reasons, notices = [], []
    for stop in ahead or stops[-1:]:
        found = [
            m
            for side in ("arr", "dep")
            for m in (stop.get("messages") or {}).get(side, [])
        ]
        if not reasons:
            texts = (m["text"] for m in found if m["kind"] == "reason")
            reasons = list(dict.fromkeys(texts))
        for message in found:
            known = {m["text"] for m in notices}
            if message["kind"] != "reason" and message["text"] not in known:
                notices.append(message)
    order = ("disruption", "equipment", "note")
    notices.sort(key=lambda m: order.index(m["kind"]))
    return reasons, notices


def title(train):
    if train["line"] and train.get("type") not in LONG_DISTANCE:
        return f"{train['line']} ({train['number']})"
    return f"{train['category']} {train['number']}"


def short_title(trip):
    if trip["line"] and trip.get("type") not in LONG_DISTANCE:
        return trip["line"]
    return title(trip)


def describe(trip, names, now):
    """State of a trip at a time, with the names of its stops."""
    stops = []
    for stop in trip["stops"]:
        cancelled = all(
            stop[f"{k}_cancelled"]
            for k in ("arr", "dep")
            if stop[f"{k}_planned"]
        )
        stops.append(
            {
                "name": names.get(stop["eva"]),
                **{k: v for k, v in stop.items() if k != "messages"},
                "cancelled": cancelled,
            }
        )
    served = [s for s in stops if not s["cancelled"]]
    passed = [s for s in served if arrives(s) <= now]
    upcoming = [s for s in served if arrives(s) > now]
    last = passed[-1] if passed else None
    following = upcoming[0] if upcoming else None
    at_stop = bool(last and following and now <= departs(last))
    # Boards reach 5 minutes back: the stops before may be unknown.
    under_way = (
        not passed
        and trip["start"] <= now
        and trip["origin"] not in {s["eva"] for s in stops}
    )
    if trip["cancelled"] or not served:
        status = "cancelled"
    elif under_way:
        status = "running"
    elif not passed or (at_stop and len(passed) == 1):
        status = "planned"
    elif following:
        status = "running"
    elif trip["destination"] not in {s["eva"] for s in stops}:
        status = "beyond"  # the known stops
    else:
        status = "finished"
    known = {s["eva"] for s in stops}
    reasons, notices = current_messages(trip["stops"], now)
    return {
        **{k: v for k, v in trip.items() if k not in HIDDEN},
        "origin_name": names.get(trip["origin"]),
        "destination_name": names.get(trip["destination"]),
        "status": status,
        "at_stop": at_stop,
        "last_stop": last and last["eva"],
        "next_stop": following and following["eva"],
        "delay": current_delay(last, following, at_stop),
        "reasons": reasons,
        "notices": notices,
        "age": now - trip["updated"],
        "stops": stops,
        "stops_without_data": [
            {"eva": eva, "name": names.get(eva)}
            for eva, cancelled in trip.get("route", [])
            if eva not in known and not cancelled
        ],
    }


def record(trip, names, coordinates):
    """All that detail() needs to know about a trip, ready for JSON."""
    evas = {s["eva"] for s in trip["stops"]}
    named = evas | {eva for eva, _ in trip.get("route", [])}
    named |= {trip["origin"], trip["destination"]}
    return {
        "trip": {k: v for k, v in trip.items() if k != "seen"},
        "names": {e: names[e] for e in named if e in names},
        "positions": {e: coordinates[e] for e in evas if e in coordinates},
    }


def detail(data, now):
    """Description of a trip from its record()."""
    trip = data["trip"]
    view = describe(trip, data["names"], now)
    view["label"] = title(trip)
    for stop in view["stops"]:
        stop["position"] = data["positions"].get(stop["eva"])
    return view
