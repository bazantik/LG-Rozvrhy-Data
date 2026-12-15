import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import async_playwright

BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
WEEKS = ("Actual", "Next")


async def load_with_retry(page, url, label, read_page, attempts=2, timeout=25000):
    for attempt in range(1, attempts + 1):
        try:
            response = await page.goto(url, timeout=timeout, wait_until="domcontentloaded")
            if response is None:
                raise ValueError("Server nevrátil odpověď.")
            if not response.ok:
                raise ValueError(f"HTTP {response.status}")
            return await read_page(page)
        except Exception as error:
            reason = str(error).splitlines()[0] if str(error) else type(error).__name__
            print(f"⚠️ {label}, pokus {attempt}/{attempts} selhal: {reason}", flush=True)
            if attempt == attempts:
                raise RuntimeError(f"Nepodařilo se načíst {label}.") from error
            await asyncio.sleep(4)


async def read_classes(page):
    await page.wait_for_selector("#selectedClass option[value]", state="attached", timeout=15000)
    classes = await page.eval_on_selector_all(
        "#selectedClass option",
        """options => options.map(o => ({id: o.value, name: o.textContent.trim()}))
                             .filter(o => o.id !== '')"""
    )
    if not classes or any(not cls["name"] for cls in classes):
        raise ValueError("Prázdný nebo neúplný seznam tříd.")
    return classes


async def read_timetable(page):
    # Šablona je v HTML už před vykreslením rozvrhu. Čekáme na obsah všech pěti dnů.
    await page.wait_for_function(
        """() => {
            const rows = [...document.querySelectorAll('.bk-timetable-days-wrapper .bk-timetable-row')];
            return rows.length >= 5 && rows.slice(0, 5).every(row =>
                row.querySelector('.bk-day-date')?.textContent.trim() &&
                row.querySelector('.day-item-hover[data-detail], .dayoff-content, .bk-timetable-absence')
            );
        }""",
        timeout=10000,
    )

    # Vše z jednoho vykreslení, aby se při opakování nesmíchaly různé pokusy.
    result = await page.evaluate(r"""() => {
        const daysOff = {};
        const events = [];
        const lessons = [];
        const rows = [...document.querySelectorAll('.bk-timetable-days-wrapper .bk-timetable-row')];

        rows.slice(0, 5).forEach((row, index) => {
            const dayOff = row.querySelector('.dayoff-content');
            if (dayOff) {
                daysOff[index] = dayOff.querySelector('.dayoff-name')?.innerText.trim() || 'Volno';
            }

            const absences = row.querySelectorAll('.bk-timetable-absence');
            for (const absence of absences) {
                const detail = JSON.parse(absence.dataset.detail || '{}');
                const text = absence.querySelector('.absence-info, .middle') || absence;
                events.push({
                    day_index: index,
                    day_abbrev: row.querySelector('.bk-day-day')?.innerText.trim() || '',
                    date: row.querySelector('.bk-day-date').innerText.trim(),
                    type: detail.absentinfo || detail.type || 'Akce',
                    description: detail.removedinfo || detail.Name || detail.description ||
                                 text.innerText.replace(/\s+/g, ' ').trim() || 'Mimo školu',
                    day: detail.day || '',
                    time: detail.time || ''
                });
            }

            for (const cell of row.querySelectorAll('.day-item-hover')) {
                const detail = JSON.parse(cell.dataset.detail);
                if (!detail.teacher) continue;
                if (!detail.day || !detail.time) {
                    throw new Error('Chybí den nebo čas hodiny.');
                }
                detail.teacher_abbrev = cell.querySelector('.teacher-name')?.innerText.trim() || '';
                const subject = cell.querySelector('.middle div')?.cloneNode(true);
                detail.subject_abbrev = '';
                if (subject) {
                    subject.querySelectorAll('.teacher-name').forEach(el => el.remove());
                    const lines = subject.innerText.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
                    if (lines.length > 1 && lines.at(-1) === detail.teacher_abbrev) {
                        lines.pop();
                    }
                    detail.subject_abbrev = lines.at(-1) || '';
                }
                lessons.push(detail);
            }
        });
        return {
            classId: document.querySelector('#selectedClass')?.value,
            week: document.querySelector('input[name=options]:checked')?.value,
            daysOff, events, lessons
        };
    }""")
    covered_days = set(result["daysOff"])
    covered_days.update(str(event["day_index"]) for event in result["events"])
    if not result["lessons"] and len(covered_days) < 5:
        raise ValueError("Rozvrh neobsahuje žádné hodiny s učitelem ani celotýdenní volno či akce.")
    return result


async def load_class(page, cls, week):
    async def read_class(page):
        result = await read_timetable(page)
        if result.get("classId") != cls["id"] or result.get("week") != week:
            raise ValueError("Stránka zobrazuje jinou třídu nebo týden.")
        return result

    label = f"třídu {cls['name']} ({week})"
    url = f"{BASE_URL}/{week}/Class/{cls['id']}"
    return await load_with_retry(page, url, label, read_class)


def add_lessons(teachers, lessons, class_name, week):
    for detail in lessons:
        room = detail.get("room", "")
        teachers.setdefault(detail["teacher"], []).append({
            "week": week,
            "class_name": class_name,
            "subject": detail.get("subjecttext", ""),
            "subject_abbrev": detail["subject_abbrev"],
            "teacher_abbrev": detail["teacher_abbrev"],
            "room": room,
            "room_abbrev": room.split(" - ")[0] if room else "",
            "day": detail["day"],
            "time": detail["time"],
            "group": detail.get("group", "")
        })


async def collect_data(page):
    classes = await load_with_retry(
        page, f"{BASE_URL}/", "seznam tříd", read_classes, attempts=3, timeout=40000
    )
    print(f"Nalezeno {len(classes)} tříd.")
    teachers = {}
    days_off = {week: {} for week in WEEKS}
    events = {week: {} for week in WEEKS}

    for week in WEEKS:
        for cls in classes:
            name = cls["name"]
            await asyncio.sleep(0.5)
            result = await load_class(page, cls, week)
            for day, description in result["daysOff"].items():
                days_off[week].setdefault(day, description)
            for event in result["events"]:
                class_events = events[week].setdefault(name, [])
                if event not in class_events:
                    class_events.append(event)
            add_lessons(teachers, result["lessons"], name, week)
            print(f"{name} ({week}): {len(result['lessons'])} hodin, "
                  f"{len(result['events'])} akcí, {len(result['daysOff'])} dnů volna.")

    if len(teachers) <= 10:
        raise RuntimeError("Staženo příliš málo dat o učitelích.")
    return {
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_off": days_off,
        "events": events,
        "teachers": teachers
    }


def save_export(data):
    target = Path("ucitele.json")
    # Stejný souborový systém umožní atomickou výměnu až po dokončení zápisu.
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=4)
        os.replace(temporary, target)


async def scrape_bakalari():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(
                locale="cs-CZ",
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                ignore_https_errors=True
            )
            data = await collect_data(await context.new_page())
        finally:
            await browser.close()

    save_export(data)
    print(f"Úspěšně hotovo! Data uložena k času: {data['last_updated']}")


if __name__ == "__main__":
    if not BASE_URL:
        sys.exit("CHYBA: Není nastavena tajná proměnná BASE_URL v GitHub Secrets!")
    try:
        asyncio.run(scrape_bakalari())
    except RuntimeError as error:
        sys.exit(f"❌ {error} Stávající JSON zůstává zachován.")
