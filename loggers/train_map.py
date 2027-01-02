"""Estimated positions of the running trains for the map of train_trips.py.

A train is placed on the straight line between two stops, by the time passed.
The browser moves it along, so every feature carries its stops and times.
"""

import csv
import re

# Longer sections come from stops with a wrong date.
MAX_SECTION_S = 12 * 3600


def load_coordinates(path):
    """({EVA number: (lon, lat)}, {EVA number: name}) of a table with
    eva, lat, lon and optionally name."""
    coordinates, names = {}, {}
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            coordinates[r["eva"]] = float(r["lon"]), float(r["lat"])
            if r.get("name"):
                names[r["eva"]] = r["name"]
    return coordinates, names


def merge_stops(stops, newer):
    """Stops with the expected times of the same stops in a newer source."""
    table = {
        (s["eva"], s[f"{side}_planned"], side): s
        for s in newer
        for side in ("arr", "dep")
    }
    merged = []
    for stop in stops:
        stop = dict(stop)
        for side in ("arr", "dep"):
            other = table.get((stop["eva"], stop[f"{side}_planned"], side))
            if stop[f"{side}_planned"] and other:
                for field in (side, f"{side}_real", f"{side}_cancelled"):
                    stop[field] = other[field]
                stop["platform"] = other["platform"] or stop["platform"]
                stop["messages"] = other["messages"]
        merged.append(stop)
    return merged


def timeline(stops):
    """[(EVA number, arrival, departure, delay at arrival)] of the served stops.

    A stop without real-time data takes over the delay of the one before. A train
    that is early waits for its scheduled departure.
    """
    result = []
    delay = None
    latest = 0
    for stop in stops:
        times, delays = [], []
        for side in ("arr", "dep"):
            planned = stop[f"{side}_planned"]
            if not planned or stop[f"{side}_cancelled"]:
                continue
            if stop[side]:
                delay = stop[side] - planned
            elif side == "dep" and delay:
                delay = max(delay, 0)
            times.append(planned + (delay or 0))
            delays.append(delay)
        if not times:
            continue
        arrival = max(times[0], latest)
        departure = latest = max(times[-1], arrival)
        result.append((stop["eva"], arrival, departure, delays[0]))
    return result


def locate(stops, coordinates, now):
    """Current section of a train, None if it is not between known stops."""
    served = [s for s in timeline(stops) if s[0] in coordinates]
    for current, following in zip(served, served[1:]):
        if current[1] <= now < following[1]:
            if following[1] - current[2] > MAX_SECTION_S:
                return None
            return {
                "from": coordinates[current[0]],
                "to": coordinates[following[0]],
                "departure": current[2],
                "arrival": following[1],
                "next": following[0],
                "delay": following[3],
            }
    return None


def destination(trip):
    """Last served stop, or the announced destination beyond the known stops."""
    target = trip["destination"]
    known = {s["eva"] for s in trip["stops"]}
    served = timeline(trip["stops"])
    if target in known and served:
        return served[-1][0]
    return target


def short_name(name):
    """Münster(Westf)Hbf -> Münster Hbf"""
    return re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()


def group(trip, long_distance):
    if trip.get("type") in long_distance:
        return "long"
    line = trip["line"] or ""
    if trip.get("type") == "CITY_TRAIN" or (
        line[:1] == "S" and line[1:2].isdigit()
    ):
        return "city"
    return "regional"
