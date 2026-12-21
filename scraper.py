from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
WEEKS = ("Actual", "Next")
FETCH_WEEKS = ("Permanent", "Actual", "Next")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
REQUEST_INTERVAL_SECONDS = 0.12
MAX_CONCURRENT_REQUESTS = 2

OBJECT_ID_RE = re.compile(r"\bconst\s+objectId\s*=\s*['\"]([^'\"]+)['\"]\s*;")
TIMETABLE_DATA_RE = re.compile(r"\bconst\s+timetableData\s*=\s*")
TIME_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::\d{2})?$")

SSL_CONTEXT = ssl.create_default_context()


class RateLimiter:
    def __init__(self, min_interval: float):
        self._min_interval = min_interval
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next_allowed - now
            if delay > 0:
                time.sleep(delay)
                now = time.monotonic()
            self._next_allowed = now + self._min_interval


class TimetableHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.classes = []
        self.rooms = []
        self.checked_week = None

        self._in_selected_class = False
        self._in_option = False
        self._option_value = ""
        self._option_text = []

        self._in_room_canvas = False
        self._room_canvas_div_depth = 0
        self._in_room_link = False
        self._in_room_span = False
        self._room_text = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)

        if tag == "select" and attr_map.get("id") == "selectedClass":
            self._in_selected_class = True
        elif self._in_selected_class and tag == "option":
            self._in_option = True
            self._option_value = (attr_map.get("value") or "").strip()
            self._option_text = []

        if tag == "input" and attr_map.get("name") == "options" and "checked" in attr_map:
            value = (attr_map.get("value") or "").strip()
            if value:
                self.checked_week = value

        if not self._in_room_canvas:
            if tag == "div" and attr_map.get("id") == "room_canvas":
                self._in_room_canvas = True
                self._room_canvas_div_depth = 1
        else:
            if tag == "div":
                self._room_canvas_div_depth += 1
            elif tag == "a":
                self._in_room_link = True
            elif tag == "span" and self._in_room_link:
                self._in_room_span = True
                self._room_text = []

    def handle_endtag(self, tag):
        if tag == "select" and self._in_selected_class:
            self._in_selected_class = False
            self._in_option = False
        elif tag == "option" and self._in_option:
            name = " ".join("".join(self._option_text).split())
            if self._option_value:
                self.classes.append({"id": self._option_value, "name": name})
            self._in_option = False
            self._option_value = ""
            self._option_text = []

        if self._in_room_canvas:
            if tag == "span" and self._in_room_span:
                room_abbrev = " ".join("".join(self._room_text).split())
                if room_abbrev:
                    self.rooms.append(room_abbrev)
                self._in_room_span = False
                self._room_text = []
            elif tag == "a" and self._in_room_link:
                self._in_room_link = False
            elif tag == "div":
                self._room_canvas_div_depth -= 1
                if self._room_canvas_div_depth <= 0:
                    self._in_room_canvas = False
                    self._room_canvas_div_depth = 0
                    self._in_room_link = False
                    self._in_room_span = False

    def handle_data(self, data):
        if self._in_option:
            self._option_text.append(data)
        if self._in_room_span:
            self._room_text.append(data)


def as_str(value) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def capitalize_first(text: str) -> str:
    clean = as_str(text)
    if not clean:
        return ""
    return clean[0].upper() + clean[1:]


def format_hhmm(value) -> str:
    text = as_str(value)
    match = TIME_HHMM_RE.match(text)
    if not match:
        return ""
    return f"{int(match.group(1))}:{match.group(2)}"


def parse_tooltip(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def extract_timetable_data(html: str) -> dict:
    match = TIMETABLE_DATA_RE.search(html)
    if not match:
        raise ValueError("V HTML chybí objekt timetableData.")
    try:
        data, _ = json.JSONDecoder().raw_decode(html, match.end())
    except json.JSONDecodeError as error:
        raise ValueError(f"Neplatný JSON v timetableData: {error.msg}") from error
    if not isinstance(data, dict):
        raise ValueError("timetableData není JSON objekt.")
    return data


def extract_object_id(html: str) -> str:
    match = OBJECT_ID_RE.search(html)
    return match.group(1).strip() if match else ""


def fetch_html(url: str, timeout: float, rate_limiter: RateLimiter) -> str:
    rate_limiter.wait()
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "cs-CZ,cs;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout, context=SSL_CONTEXT) as response:
        status = getattr(response, "status", 200)
        if status < 200 or status >= 300:
            raise ValueError(f"HTTP {status}")
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def load_with_retry(url: str, label: str, parse_html, rate_limiter: RateLimiter, attempts=3, timeout=25.0):
    for attempt in range(1, attempts + 1):
        try:
            html = fetch_html(url, timeout=timeout, rate_limiter=rate_limiter)
            return parse_html(html)
        except Exception as error:
            reason = str(error).splitlines()[0] if str(error) else type(error).__name__
            print(f"⚠️ {label}, pokus {attempt}/{attempts} selhal: {reason}", flush=True)
            if attempt == attempts:
                raise RuntimeError(f"Nepodařilo se načíst {label}.") from error
            time.sleep(2 * attempt)


def parse_index_page(html: str):
    parser = TimetableHTMLParser()
    parser.feed(html)
    classes = parser.classes
    if not classes or any(not cls["name"] for cls in classes):
        raise ValueError("Prázdný nebo neúplný seznam tříd.")
    return classes, set(parser.rooms)


def parse_class_page(html: str, cls: dict, week: str) -> dict:
    parser = TimetableHTMLParser()
    parser.feed(html)

    object_id = extract_object_id(html)
    if object_id != cls["id"] or parser.checked_week != week:
        raise ValueError(
            f"Stránka zobrazuje jinou třídu nebo týden (objectId={object_id!r}, week={parser.checked_week!r})."
        )

    timetable_data = extract_timetable_data(html)
    days = timetable_data.get("Days")
    if not isinstance(days, list) or len(days) < 5:
        raise ValueError("timetableData neobsahuje 5 pracovních dnů.")

    dates = {}
    day_offs = {}
    events = []
    lessons = []
    teachers_seen = set()
    rooms_seen = set()

    for day_index, day_obj in enumerate(days[:5]):
        if not isinstance(day_obj, dict):
            raise ValueError(f"Neplatná struktura dne {day_index}.")

        date_str = as_str(day_obj.get("Date"))
        day_abbrev = capitalize_first(day_obj.get("DayAbbrev"))
        if week in WEEKS and not date_str:
            raise ValueError(f"Chybí datum dne {day_index}.")
        if date_str:
            dates[day_index] = date_str

        if day_obj.get("DayOff"):
            day_off_name = capitalize_first(day_obj.get("DayOffName")) or "Volno"
            day_offs[day_index] = {
                "day_abbrev": day_abbrev,
                "date": date_str,
                "name": day_off_name,
            }
            continue

        for absence in day_obj.get("Absences") or []:
            if not isinstance(absence, dict):
                continue
            tooltip = parse_tooltip(absence.get("TooltipDetails"))
            event_time = as_str(tooltip.get("time"))
            if not event_time:
                begin_str = format_hhmm(absence.get("Begin"))
                end_str = format_hhmm(absence.get("End"))
                if begin_str and end_str:
                    event_time = f"{begin_str} - {end_str}"

            events.append({
                "day_index": day_index,
                "day_abbrev": day_abbrev,
                "date": date_str,
                "type": as_str(tooltip.get("absentinfo")) or as_str(tooltip.get("type")) or "Akce",
                "description": (
                    as_str(tooltip.get("removedinfo"))
                    or as_str(tooltip.get("Name"))
                    or as_str(tooltip.get("description"))
                    or as_str(absence.get("Caption"))
                    or "Mimo školu"
                ),
                "day": as_str(tooltip.get("day")),
                "time": event_time,
            })

        for hour in day_obj.get("Hours") or []:
            if not isinstance(hour, dict):
                continue
            for atom in hour.get("Atoms") or []:
                if not isinstance(atom, dict):
                    continue
                tooltip = parse_tooltip(atom.get("TooltipDetails"))
                atom_type = as_str(atom.get("Type")).lower()
                tooltip_type = as_str(tooltip.get("type")).lower()
                if atom_type in ("removed", "absent") or tooltip_type in ("removed", "absent"):
                    continue

                teacher = as_str(atom.get("TeacherFullname")) or as_str(tooltip.get("teacher"))
                if not teacher:
                    continue

                teachers_seen.add(teacher)

                room_raw = as_str(atom.get("Room"))
                room = as_str(atom.get("RoomFullName")) or as_str(tooltip.get("room")) or room_raw
                room_abbrev = room_raw or (room.split(" - ")[0].strip() if room else "")
                if room_abbrev:
                    rooms_seen.add(room_abbrev)

                if week == "Permanent":
                    continue

                day_text = as_str(tooltip.get("day")) or as_str(atom.get("Day"))
                time_text = as_str(tooltip.get("time")) or as_str(atom.get("Time"))
                if not day_text or not time_text:
                    raise ValueError("Chybí den nebo čas hodiny.")

                lessons.append({
                    "teacher": teacher,
                    "lesson": {
                        "week": week,
                        "class_name": cls["name"],
                        "subject": as_str(atom.get("SubjectText")) or as_str(tooltip.get("subjecttext")),
                        "subject_abbrev": as_str(atom.get("SubjectAbbrev")),
                        "teacher_abbrev": as_str(atom.get("Teacher")),
                        "room": room,
                        "room_abbrev": room_abbrev,
                        "day": day_text,
                        "time": time_text,
                        "group": as_str(tooltip.get("group")) or as_str(atom.get("GroupsFullNames")),
                    },
                })

    if week == "Permanent" and not teachers_seen:
        raise ValueError("Stálý rozvrh neobsahuje žádné hodiny s učitelem.")

    return {
        "dates": dates,
        "day_offs": day_offs,
        "events": events,
        "lessons": lessons,
        "teachers_seen": teachers_seen,
        "rooms_seen": rooms_seen,
    }


def load_class(cls: dict, week: str, rate_limiter: RateLimiter) -> dict:
    label = f"třídu {cls['name']} ({week})"
    url = f"{BASE_URL}/{week}/Class/{cls['id']}"
    return load_with_retry(
        url,
        label,
        lambda html: parse_class_page(html, cls, week),
        rate_limiter=rate_limiter,
    )


def collect_data() -> dict:
    rate_limiter = RateLimiter(REQUEST_INTERVAL_SECONDS)
    classes, rooms = load_with_retry(
        f"{BASE_URL}/",
        "seznam tříd",
        parse_index_page,
        rate_limiter=rate_limiter,
        attempts=3,
        timeout=30.0,
    )
    print(f"Nalezeno {len(classes)} tříd, {len(rooms)} učeben v přehledu.", flush=True)

    tasks = [(week, cls) for week in FETCH_WEEKS for cls in classes]
    fetched = {}

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_REQUESTS) as executor:
        future_map = {
            executor.submit(load_class, cls, week, rate_limiter): (week, cls["id"])
            for week, cls in tasks
        }
        try:
            for future, key in future_map.items():
                fetched[key] = future.result()
        except Exception:
            for future in future_map:
                future.cancel()
            raise

    teachers = {}
    days_off = {week: {} for week in WEEKS}
    events = {week: {} for week in WEEKS}
    week_dates = {week: {} for week in WEEKS}
    day_off_by_week_day = {week: {day_idx: [] for day_idx in range(5)} for week in WEEKS}

    # 1. Stálý rozvrh (Permanent): naplní kompletní seznam učitelů a učeben
    for cls in classes:
        result = fetched[("Permanent", cls["id"])]
        for teacher in sorted(result["teachers_seen"]):
            teachers.setdefault(teacher, [])
        rooms.update(result["rooms_seen"])
        print(
            f"{cls['name']} (Permanent): {len(result['teachers_seen'])} učitelů, "
            f"{len(result['rooms_seen'])} učeben.",
            flush=True,
        )

    # 2. Aktuální a příští týden (Actual, Next): reálné hodiny, akce, dny volna a data
    for week in WEEKS:
        for cls in classes:
            name = cls["name"]
            result = fetched[(week, cls["id"])]
            rooms.update(result["rooms_seen"])

            for day_index in range(5):
                date_str = result["dates"].get(day_index)
                if date_str:
                    week_dates[week].setdefault(str(day_index), date_str)

                day_off_info = result["day_offs"].get(day_index)
                if day_off_info:
                    day_off_by_week_day[week][day_index].append((name, day_off_info))

            for event in result["events"]:
                class_events = events[week].setdefault(name, [])
                if event not in class_events:
                    class_events.append(event)

            for item in result["lessons"]:
                teachers.setdefault(item["teacher"], []).append(item["lesson"])

            print(
                f"{name} ({week}): {len(result['lessons'])} hodin, "
                f"{len(result['events'])} akcí, {len(result['day_offs'])} dnů volna.",
                flush=True,
            )

        # Celoškolní volno -> days_off; volno jen části tříd -> třídní celodenní akce
        for day_index in range(5):
            entries = day_off_by_week_day[week][day_index]
            if len(entries) == len(classes):
                days_off[week][str(day_index)] = entries[0][1]["name"]
            elif entries:
                for class_name, info in entries:
                    event = {
                        "day_index": day_index,
                        "day_abbrev": info["day_abbrev"],
                        "date": info["date"],
                        "type": "Volno",
                        "description": info["name"],
                        "day": "",
                        "time": "",
                    }
                    class_events = events[week].setdefault(class_name, [])
                    if event not in class_events:
                        class_events.append(event)

    if len(teachers) <= 10:
        raise RuntimeError("Staženo příliš málo dat o učitelích.")

    sorted_rooms = sorted(rooms, key=lambda room: (room.casefold(), room))

    return {
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "classes": [cls["name"] for cls in classes],
        "rooms": sorted_rooms,
        "week_dates": week_dates,
        "days_off": days_off,
        "events": events,
        "teachers": teachers,
    }


def save_export(data: dict) -> None:
    target = Path("ucitele.json")
    # Stejný souborový systém umožní atomickou výměnu až po dokončení zápisu.
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=4)
        os.replace(temporary, target)


def scrape_bakalari() -> None:
    data = collect_data()
    save_export(data)
    print(f"Úspěšně hotovo! Data uložena k času: {data['last_updated']}", flush=True)


if __name__ == "__main__":
    if not BASE_URL:
        sys.exit("CHYBA: Není nastavena tajná proměnná BASE_URL v GitHub Secrets!")
    try:
        scrape_bakalari()
    except RuntimeError as error:
        sys.exit(f"❌ {error} Stávající JSON zůstává zachován.")
