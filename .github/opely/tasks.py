"""
OPELY — jobs that GitHub runs for the site (see .github/workflows/opely.yml)

  python3 .github/opely/tasks.py needs-converter   exit code 0 if a file must be converted
  python3 .github/opely/tasks.py convert           Word, PowerPoint and similar files -> PDF
  python3 .github/opely/tasks.py needs-ocr-check   exit code 0 if a PDF hasn't been checked for text yet
  python3 .github/opely/tasks.py ocr-plan          checks them; exit code 0 if a scanned one needs its text read
  python3 .github/opely/tasks.py ocr               reads the text of scanned PDFs (OCR), so students can copy it
  python3 .github/opely/tasks.py tidy              deletes announcements whose "remove after" time has passed
  python3 .github/opely/tasks.py needs-notify      exit code 0 if there are notifications to send (and they are set up)
  python3 .github/opely/tasks.py notify            sends them: new lectures, labs and announcements

Only the Python that comes with GitHub's machines is used. LibreOffice does the converting, OCRmyPDF
(with Tesseract, English and Arabic) reads scanned pages, and pywebpush sends the notifications (installed by the job only when there is something to send).
"""
import glob
import json
import re
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

# File endings that become PDFs. Spreadsheets are left as they are: as PDFs they are hard to read.
CONVERT = {".doc", ".docx", ".odt", ".rtf", ".ppt", ".pptx", ".pps", ".ppsx", ".odp"}
DATA = sorted(glob.glob("data/*.json"))
# The site's times are written in Iraq time (UTC+3), the way admins type them
LOCAL = timezone(timedelta(hours=3))


def entries(data):
    """Every file entry in a department file: lecture files, lab files, sources, and files added for a final exam."""
    for stage in data.get("stages", []):
        for final in stage.get("finals", []) or []:
            for entry in final.get("study", []) or []:
                if entry.get("url"):  # the others only point at a lecture, a lab or a source
                    yield entry
        for course in stage.get("courses", []):
            for lecture in course.get("lectures", []) + course.get("labs", []):
                for entry in lecture.get("files", []):
                    yield entry
            for entry in course.get("sources", []):
                yield entry


def waiting():
    """The (file, entry) pairs that still need converting."""
    found = []
    for name in DATA:
        data = json.loads(Path(name).read_text(encoding="utf-8"))
        for entry in entries(data):
            url = entry.get("url", "")
            if url and not url.startswith("http") and Path(url).suffix.lower() in CONVERT and Path(url).exists():
                found.append((name, url))
    return found


def convert():
    changed = 0
    for name in DATA:
        path = Path(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        touched = False
        for entry in entries(data):
            url = entry.get("url", "")
            source = Path(url)
            if not url or url.startswith("http") or source.suffix.lower() not in CONVERT or not source.exists():
                continue
            print("Converting", url, flush=True)
            subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(source.parent), str(source)],
                           check=False, timeout=300, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            pdf = source.with_suffix(".pdf")
            if not pdf.exists() or pdf.stat().st_size == 0:
                print("  could not convert it; it stays as it is", flush=True)
                continue
            entry["url"] = pdf.as_posix()
            # A label that is the file's name gets the new ending too: "Week 3.pptx" -> "Week 3.pdf"
            label = entry.get("label", "")
            if label.lower().endswith(source.suffix.lower()):
                entry["label"] = label[: -len(source.suffix)] + ".pdf"
            source.unlink()  # the PDF replaces it, which also saves space
            touched = True
            changed += 1
        if touched:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Converted", changed, "file(s).")


# ----- Scanned PDFs: their text is read (OCR) and laid invisibly over each page, so it can be
# selected, copied, searched and translated like any PDF. Pages that already have text are left as they are.
# Each PDF is checked once: files/.ocr-checked.json remembers the ones done (by size, so a replaced file
# is checked again).
CHECKED = Path("files/.ocr-checked.json")
TODO = Path("/tmp/opely-ocr-todo.json")
OCR_BUDGET = 40 * 60  # seconds per run; what is left is done by the next run


def checked():
    try:
        return json.loads(CHECKED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember(done):
    CHECKED.parent.mkdir(parents=True, exist_ok=True)
    CHECKED.write_text(json.dumps(done, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def unchecked_pdfs():
    """The PDFs of the site that haven't been checked for text yet (or were replaced since)."""
    done, found = checked(), []
    for name in DATA:
        data = json.loads(Path(name).read_text(encoding="utf-8"))
        for entry in entries(data):
            url = entry.get("url", "")
            path = Path(url)
            if not url or url.startswith("http") or path.suffix.lower() != ".pdf" or not path.exists():
                continue
            if done.get(url, {}).get("size") != path.stat().st_size and url not in found:
                found.append(url)
    return found


def pages_without_text(path):
    """How many pages have no text to select (pdftotext finds nothing on them)."""
    info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=60)
    pages = next((int(line.split()[-1]) for line in info.stdout.splitlines() if line.startswith("Pages:")), 0)
    empty = 0
    for page in range(1, pages + 1):
        text = subprocess.run(["pdftotext", "-f", str(page), "-l", str(page), "-q", str(path), "-"],
                              capture_output=True, text=True, timeout=60).stdout
        if len("".join(text.split())) < 15:
            empty += 1
    return empty, pages


def ocr_plan():
    """Checks the new PDFs. Ones with text everywhere are remembered as done; the rest are listed for OCR."""
    done, todo = checked(), []
    for url in unchecked_pdfs():
        try:
            empty, pages = pages_without_text(Path(url))
        except (OSError, subprocess.SubprocessError):
            empty, pages = 0, 0
        if empty:
            print(f"{url}: {empty} of {pages} page(s) have no text; their text will be read", flush=True)
            todo.append(url)
        else:
            done[url] = {"size": Path(url).stat().st_size, "result": "has text"}
    remember(done)
    TODO.write_text(json.dumps(todo), encoding="utf-8")
    return bool(todo)


def ocr():
    import time
    started, done = time.time(), checked()
    todo = json.loads(TODO.read_text(encoding="utf-8")) if TODO.exists() else []
    for url in todo:
        if time.time() - started > OCR_BUDGET:
            print("Time is up for this run; the rest is done by the next one.", flush=True)
            break
        source, result = Path(url), "read"
        out = source.with_name(source.stem + ".ocr-tmp.pdf")
        print("Reading the text of", url, flush=True)
        try:
            # --skip-text: pages that already have text are kept as they are; only scanned pages are read.
            # --output-type pdf: the pages stay exactly as they were, with the text added invisibly over them.
            run = subprocess.run(["ocrmypdf", "--skip-text", "--rotate-pages", "--output-type", "pdf", "--optimize", "0",
                                  "-l", "eng+ara", "--jobs", "2", str(source), str(out)],
                                 capture_output=True, text=True, timeout=1200)
            if run.returncode == 0 and out.exists() and out.stat().st_size > 0:
                out.replace(source)  # the same address, so lectures keep pointing to it
            else:
                result = "could not read (code %d)" % run.returncode
                print("  " + (run.stderr.strip().splitlines() or ["could not read it"])[-1], flush=True)
        except subprocess.TimeoutExpired:
            result = "too long to read"
            print("  it took too long; it stays as it is", flush=True)
        finally:
            if out.exists():
                out.unlink()
        done[url] = {"size": source.stat().st_size, "result": result}
        remember(done)
    print("Done.")


def ended(until, now):
    if len(until) <= 10:  # a date alone lasts the whole day
        return until < now.strftime("%Y-%m-%d")
    try:
        return datetime.fromisoformat(until).replace(tzinfo=LOCAL) < now
    except ValueError:
        return False


def tidy():
    now = datetime.now(LOCAL)
    removed = 0
    for name in DATA:
        path = Path(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        news = data.get("announcements", [])
        kept = [item for item in news if not (item.get("until") and ended(item["until"], now))]
        if len(kept) != len(news):
            removed += len(news) - len(kept)
            data["announcements"] = kept
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Removed", removed, "ended announcement(s).")


# ---------------------------------------------------------------------------------------------
# Notifications (see cloudflare/SETUP.md)
#   What is new is found by comparing the department files before and after the save that was
#   just pushed. Each student follows stages ("topics" like "cs-stage1"); the list of students
#   comes from Opely's helper on Cloudflare, and each one gets the news of their stages.
# ---------------------------------------------------------------------------------------------
PUSH_URL = os.environ.get("OPELY_PUSH_URL", "").strip().rstrip("/")
PUSH_SECRET = os.environ.get("OPELY_PUSH_SECRET", "").strip()
VAPID_PRIVATE = os.environ.get("OPELY_VAPID_PRIVATE", "").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "")
MESSAGES = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "opely-messages.json"
NO_COMMIT = "0" * 40

WORDS = {
    "en": {"lecture": ("New lecture: {code}", "{n} new lectures: {code}"),
           "lab": ("New lab: {code}", "{n} new labs: {code}"),
           "cancel": "Cancelled: {code}",
           "quiz": "Quiz: {code}", "exam": "Exam: {code}", "deadline": "Deadline: {code}", "other": "{code}",
           "discussion": "Discussion: {code}", "submission": "Submission: {code}", "midterm": "Midterm: {code}",
           "finals": "Final exams timetable",
           "many": "{n} updates in Opely", "test": "Opely"},
    "ar": {"lecture": ("محاضرة جديدة: {code}", "محاضرات جديدة ({n}): {code}"),
           "lab": ("مختبر جديد: {code}", "مختبرات جديدة ({n}): {code}"),
           "cancel": "أُلغيت: {code}",
           "quiz": "كويز: {code}", "exam": "امتحان: {code}", "deadline": "موعد تسليم: {code}", "other": "{code}",
           "discussion": "مناقشة: {code}", "submission": "تسليم: {code}", "midterm": "امتحان نصفي: {code}",
           "finals": "جدول الامتحانات النهائية",
           "many": "تحديثات في Opely ({n})", "test": "Opely"},
}


def at_commit(path, commit):
    """A file of the repository as it was in a commit (None if it wasn't there)."""
    if not commit or commit == NO_COMMIT:
        return None
    address = "https://api.github.com/repos/%s/contents/%s?ref=%s" % (REPO, urllib.parse.quote(path), commit)
    ask = urllib.request.Request(address, headers={"Accept": "application/vnd.github.raw+json", "User-Agent": "Opely",
                                                   "Authorization": "Bearer " + os.environ.get("GH_TOKEN", "")})
    try:
        with urllib.request.urlopen(ask, timeout=30) as answer:
            return json.loads(answer.read().decode("utf-8"))
    except Exception:  # missing, or not readable
        return None


def all_ids(value, found):
    """Every "id" anywhere in a department file, archive included (restored things aren't new)."""
    if isinstance(value, dict):
        if isinstance(value.get("id"), str):
            found.add(value["id"])
        for inner in value.values():
            all_ids(inner, found)
    elif isinstance(value, list):
        for inner in value:
            all_ids(inner, found)
    return found


def site_address():
    owner, _, name = REPO.partition("/")
    if name.lower() == (owner + ".github.io").lower():
        return "https://%s.github.io/" % owner.lower()
    return "https://%s.github.io/%s/" % (owner.lower(), name)


def has_ended(item, now):
    until = item.get("until")
    return bool(until) and ended(until, now)


DAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]  # Monday first, as in Python
KINDS = {"en": {"quiz": "Quiz", "exam": "Exam", "deadline": "Deadline", "other": "Event", "discussion": "Discussion",
                "submission": "Submission", "midterm": "Midterm", "final": "Final exam", "lecture": "Lecture", "lab": "Lab"},
         "ar": {"quiz": "كويز", "exam": "امتحان", "deadline": "موعد تسليم", "other": "موعد", "discussion": "مناقشة",
                "submission": "تسليم", "midterm": "امتحان نصفي", "final": "امتحان نهائي", "lecture": "محاضرة", "lab": "مختبر"}}
CHANGES = {"en": {"postponed": "Postponed: {what}", "cancelled": "Cancelled: {what}", "changed": "Time changed: {what}",
                  "back": "Back on: {what}", "moved": "Rescheduled: {what}", "room": "Room changed: {what}", "updated": "Updated: {what}", "study": "What to study: {what}",
                  "class_new": "New class: {what}", "class_changed": "Schedule change: {what}", "class_gone": "Class removed: {what}",
                  "week": "New weekly schedule", "files": "New files: {what}", "news": "Updated: {what}",
                  "now": "Now {when}", "was": "was {when}", "soon": "New date soon"},
           "ar": {"postponed": "تأجّل: {what}", "cancelled": "أُلغي: {what}", "changed": "تغيّر الموعد: {what}",
                  "back": "عاد إلى موعده: {what}", "moved": "تغيّر موعد: {what}", "room": "تغيّرت القاعة: {what}", "updated": "تحديث: {what}", "study": "المطلوب للامتحان: {what}",
                  "class_new": "جديد في الجدول: {what}", "class_changed": "تغيير في الجدول: {what}", "class_gone": "حُذفت من الجدول: {what}",
                  "week": "جدول أسبوعي جديد", "files": "ملفات جديدة: {what}", "news": "تحديث: {what}",
                  "now": "الآن {when}", "was": "كان {when}", "soon": "الموعد الجديد قريبًا"}}


def day_text(date, lang):
    day = datetime.strptime(date, "%Y-%m-%d")
    return day.strftime("%a %d %b") if lang == "en" else "%s %d/%d" % (DAYS_AR[day.weekday()], day.day, day.month)


def when_text(date, time, lang, end=""):
    return day_text(date, lang) + ((" " + time + (("–" + end) if end else "")) if time else "")


def week_text(item, lang):
    """A weekly class's time: "Sun 09:00–10:30 · Hall 1" (its day is 0 Sunday … 6 Saturday)."""
    day = int(item.get("day") or 0)
    name = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][day] if lang == "en" else DAYS_AR[(day + 6) % 7]
    return " · ".join(x for x in [name + " " + (item.get("start") or "") + "–" + (item.get("end") or ""), item.get("room") or ""] if x)


def group_of(item):
    return re.sub(r"[^a-z0-9]", "", (item.get("group") or "").lower())


def change(entry_id, topic, url, kind, what, body, group=""):
    """A change, written in both languages: what is {"en", "ar"}, body is {"en", "ar"}."""
    return {"id": entry_id, "topics": [topic], "group": group, "kind": "change", "url": url,
            "title_en": CHANGES["en"][kind].format(what=what["en"]), "title_ar": CHANGES["ar"][kind].format(what=what["ar"]),
            "body_en": body["en"], "body": body["ar"]}


def study_of(item):
    """What to study for an exam, to compare. A Word or PowerPoint file that became a PDF is still the same file."""
    pdf = lambda url: re.sub(r"\.(pptx?|docx?|ppsx?|odp|odt|rtf)$", ".pdf", url or "", flags=re.I)
    return [(e.get("lecture"), e.get("lab"), pdf(e.get("source")), pdf(e.get("file")), pdf(e.get("url")), e.get("pages") or "")
            for e in item.get("study", []) or []]


def compare_dated(old_item, item, kind, topic, url, name, today, start_key):
    """An activity or a final exam that was there before: postponed, cancelled, back on, moved, a new room, a new note."""
    end_key = "end" if start_key == "start" else None
    what = {lang: KINDS[lang].get(kind, KINDS[lang]["other"]) + " · " + name for lang in ("en", "ar")}
    group = group_of(item) or group_of(old_item)
    key = "change:" + topic + ":" + str(item.get("id"))
    if max(item.get("date") or "", old_item.get("date") or "") < today:
        return None  # all in the past
    status, was_status = item.get("status") or "", old_item.get("status") or ""
    reason = item.get("reason") or ""
    tail = lambda text: text + ((" · " + reason) if reason else "")
    now = {lang: when_text(item["date"], item.get(start_key) or "", lang, item.get(end_key) or "" if end_key else "") for lang in ("en", "ar")}
    if status == "cancelled" and was_status != "cancelled":
        return change(key, topic, url, "cancelled", what, {lang: tail(now[lang]) for lang in now}, group)
    if was_status == "cancelled" and status != "cancelled":
        return change(key, topic, url, "back", what, now, group)
    moved = (item.get("date"), item.get(start_key) or "") != (old_item.get("date"), old_item.get(start_key) or "")
    if moved or (status == "postponed" and was_status != "postponed"):
        first = old_item if moved else (item.get("was") or old_item)
        same = (item.get("date"), item.get(start_key) or "") == (first.get("date"), first.get(start_key) or "")
        body = {lang: CHANGES[lang]["soon"] if same else CHANGES[lang]["now"].format(when=now[lang]) + " (" +
                CHANGES[lang]["was"].format(when=when_text(first["date"], first.get(start_key) or "", lang)) + ")" for lang in now}
        return change(key, topic, url, "postponed" if status == "postponed" else "changed", what, {lang: tail(body[lang]) for lang in body}, group)
    if (item.get("room") or "") != (old_item.get("room") or "") and item.get("room"):
        return change(key, topic, url, "room", what, {lang: item["room"] + " · " + now[lang] for lang in now}, group)
    if (item.get("note") or "") != (old_item.get("note") or "") or (item.get("reason") or "") != (old_item.get("reason") or ""):
        text = item.get("reason") if (item.get("reason") or "") != (old_item.get("reason") or "") else item.get("note")
        return change(key, topic, url, "updated", what, {lang: " · ".join(x for x in [now[lang], text or ""] if x) for lang in now}, group)
    return None


def find_news(before, after):
    """The new things, and the changes, of one push, each with the topics (stages) it is for."""
    catalog = at_commit("catalog.json", after) or {}
    departments = [d for u in catalog.get("universities", []) for f in u.get("faculties", []) for d in f.get("departments", [])]
    now = datetime.now(LOCAL)
    today = now.strftime("%Y-%m-%d")
    news = []
    for dept in departments:
        new = at_commit(dept["data"], after)
        if not new:
            continue
        old = at_commit(dept["data"], before)
        if old is None:  # a department that was just added: nothing in it counts as news
            continue
        known = all_ids(old, set())
        stages = [stage["id"] for stage in new.get("stages", [])]
        for stage in new.get("stages", []):
            topic = dept["id"] + "-" + stage["id"]
            old_stage = next((s for s in old.get("stages", []) if s.get("id") == stage["id"]), {})
            old_lectures = {l.get("id"): l for c in old_stage.get("courses", []) for part in ("lectures", "labs") for l in c.get(part, []) or []}
            courses = {c.get("id"): c for c in stage.get("courses", [])}
            title_of = lambda item: (courses.get(item.get("course")) or {}).get("title") or item.get("title") or ""
            schedule_url = "#%s-%s-schedule" % (dept["id"], stage["id"])

            # New lectures and labs; and new files in ones that were there
            for course in stage.get("courses", []):
                for kind, part, link in (("lecture", "lectures", ""), ("lab", "labs", "-labs")):
                    base = "#%s-%s-%s%s" % (dept["id"], stage["id"], course["id"], link)
                    fresh = [item for item in course.get(part, []) if item.get("id") and item["id"] not in known]
                    if fresh:
                        news.append({
                            "id": kind + ":" + topic + ":" + course["id"], "topics": [topic], "kind": kind, "count": len(fresh),
                            "code": course.get("code", ""), "body": "، ".join(item.get("title", "") for item in fresh[:4]),
                            "body_en": ", ".join(item.get("title", "") for item in fresh[:4]),
                            "url": base + ("-" + fresh[0]["id"] if len(fresh) == 1 else ""),
                        })
                    grown = [item for item in course.get(part, []) if item.get("id") in old_lectures and
                             len(item.get("files") or []) > len(old_lectures[item["id"]].get("files") or [])]
                    if grown:
                        names = [item.get("title", "") for item in grown[:4]]
                        code = course.get("code", "") or course.get("title", "")
                        news.append(change("files:" + topic + ":" + course["id"] + ":" + part, topic,
                                           base + ("-" + grown[0]["id"] if len(grown) == 1 else ""), "files",
                                           {"en": code, "ar": code}, {"en": ", ".join(names), "ar": "، ".join(names)}))

            # The weekly classes: new ones (a whole new timetable is one message), changed, removed; dates cancelled or back on
            old_classes = {c.get("id"): c for c in old_stage.get("schedule", []) or []}
            new_classes = [c for c in stage.get("schedule", []) or [] if c.get("id")]
            added = [c for c in new_classes if c["id"] not in old_classes]
            if len(added) >= 3:
                names = sorted({title_of(c) for c in added if title_of(c)})
                news.append({"id": "week:" + topic, "topics": [topic], "group": "", "kind": "change", "url": schedule_url,
                             "title_en": CHANGES["en"]["week"], "title_ar": CHANGES["ar"]["week"],
                             "body_en": ", ".join(names[:4]), "body": "، ".join(names[:4])})
            else:
                for item in added:
                    name = title_of(item)
                    news.append(change("class:" + topic + ":" + item["id"], topic, schedule_url, "class_new", {"en": name, "ar": name},
                                       {lang: week_text(item, lang) for lang in ("en", "ar")}, group_of(item)))
            for item in new_classes:
                was = old_classes.get(item["id"])
                if not was:
                    continue
                name = title_of(item)
                fields = ("day", "start", "end", "room", "teacher", "kind", "group", "semester")
                if any((item.get(f) or "") != (was.get(f) or "") for f in fields):
                    body = {lang: CHANGES[lang]["now"].format(when=week_text(item, lang)) + (
                        " (" + CHANGES[lang]["was"].format(when=week_text(was, lang)) + ")"
                        if week_text(item, lang) != week_text(was, lang) else "") for lang in ("en", "ar")}
                    group = group_of(item) if group_of(item) == group_of(was) else ""  # a class moved to another group: everyone hears
                    news.append(change("class:" + topic + ":" + item["id"], topic, schedule_url, "class_changed", {"en": name, "ar": name}, body, group))
                # Dates cancelled, only the ones that weren't before, and not past ones; and dates back on
                was_off = {e.get("date"): e for e in was.get("cancelled", []) or []}
                is_off = {e.get("date"): e for e in item.get("cancelled", []) or []}
                fresh = sorted(d for d in is_off if d and d >= today and d not in was_off)
                back = sorted(d for d in was_off if d and d >= today and d not in is_off)
                if fresh:
                    note = next((is_off[d].get("note") for d in fresh if is_off[d].get("note")), "")
                    news.append({
                        "id": "cancel:" + topic + ":" + str(item.get("id")), "topics": [topic], "group": group_of(item), "kind": "cancel",
                        "code": name, "body_en": ", ".join(day_text(d, "en") for d in fresh[:4]) + ((" · " + note) if note else ""),
                        "body": "، ".join(day_text(d, "ar") for d in fresh[:4]) + ((" · " + note) if note else ""),
                        "url": schedule_url,
                    })
                if back:
                    news.append(change("back:" + topic + ":" + str(item.get("id")), topic, schedule_url, "back", {"en": name, "ar": name},
                                       {lang: ", ".join(when_text(d, item.get("start") or "", lang) for d in back[:4]) for lang in ("en", "ar")},
                                       group_of(item)))
            # Single dates moved to another day or time (rescheduled), and moves undone
            for item in new_classes:
                name = title_of(item)
                old_moves = {e.get("date"): e for e in (old_classes.get(item["id"]) or {}).get("moved", []) or []}
                for entry in item.get("moved", []) or []:
                    if not entry.get("date") or max(entry["date"], entry.get("to") or "") < today:
                        continue
                    before_move = old_moves.get(entry["date"])
                    if before_move and all(before_move.get(k) == entry.get(k) for k in ("to", "start", "end", "room", "note")):
                        continue
                    body = {lang: CHANGES[lang]["now"].format(when=when_text(entry["to"], entry.get("start") or "", lang, entry.get("end") or "")) +
                            ((" · " + entry["room"]) if entry.get("room") else "") + " (" +
                            CHANGES[lang]["was"].format(when=when_text(entry["date"], item.get("start") or "", lang)) + ")" +
                            ((" · " + entry["note"]) if entry.get("note") else "") for lang in ("en", "ar")}
                    news.append(change("moved:" + topic + ":" + item["id"] + ":" + entry["date"], topic, schedule_url, "moved",
                                       {"en": name, "ar": name}, body, group_of(item)))
                new_dates_moved = {e.get("date") for e in item.get("moved", []) or []}
                for date, entry in old_moves.items():
                    if date and date >= today and date not in new_dates_moved and item["id"] in old_classes:
                        news.append(change("moved:" + topic + ":" + item["id"] + ":" + date, topic, schedule_url, "back",
                                           {"en": name, "ar": name}, {lang: when_text(date, item.get("start") or "", lang) for lang in ("en", "ar")},
                                           group_of(item)))
            for cid, was in old_classes.items():
                if cid and cid not in {c["id"] for c in new_classes}:
                    if was.get("course") and was["course"] not in courses:
                        continue  # its course was deleted or archived: not news
                    name = title_of(was)
                    news.append(change("class:" + topic + ":" + cid, topic, schedule_url, "class_gone", {"en": name, "ar": name},
                                       {lang: week_text(was, lang) for lang in ("en", "ar")}, group_of(was)))

            # Activities (a quiz, a discussion...): new ones, and every change to the ones already there
            old_dates = {d.get("id"): d for d in old_stage.get("dates", []) or []}
            new_dates = [d for d in stage.get("dates", []) or [] if d.get("id") and d.get("date")]
            for item in new_dates:
                if item["id"] not in known:
                    if item["date"] < today or item.get("status") == "cancelled":
                        continue
                    tail = ((" " + item["time"]) if item.get("time") else "") + ((" · " + item["note"]) if item.get("note") else "")
                    news.append({
                        "id": "date:" + topic + ":" + item["id"], "topics": [topic], "kind": "date", "date_kind": item.get("kind") or "other",
                        "group": group_of(item), "code": title_of(item),
                        "body_en": day_text(item["date"], "en") + tail, "body": day_text(item["date"], "ar") + tail,
                        "url": schedule_url,
                    })
                elif item["id"] in old_dates:
                    found = compare_dated(old_dates[item["id"]], item, item.get("kind") or "other", topic, schedule_url, title_of(item), today, "time")
                    if found:
                        news.append(found)
            gone_ids = {d["id"] for d in new_dates}
            for did, was in old_dates.items():  # deleted before its day, and not cancelled already: students hear it is off
                if did and did not in gone_ids and (was.get("date") or "") >= today and was.get("status") != "cancelled":
                    if was.get("course") and was["course"] not in courses:
                        continue
                    what = {lang: KINDS[lang].get(was.get("kind") or "other", KINDS[lang]["other"]) + " · " + title_of(was) for lang in ("en", "ar")}
                    news.append(change("change:" + topic + ":" + did, topic, schedule_url, "cancelled", what,
                                       {lang: when_text(was["date"], was.get("time") or "", lang) for lang in ("en", "ar")}, group_of(was)))

            # The final exams: a new timetable (or new exams in it), and every change to an exam already there
            finals_url = "#%s-%s-schedule-finals" % (dept["id"], stage["id"])
            old_finals = {f.get("id"): f for f in old_stage.get("finals", []) or []}
            new_finals = [f for f in stage.get("finals", []) or [] if f.get("id") and f.get("date")]
            fresh_finals = [f for f in new_finals if f["id"] not in known and f["date"] >= today and f.get("status") != "cancelled"]
            if fresh_finals:
                names = [title_of(f) for f in sorted(fresh_finals, key=lambda f: f["date"])]
                news.append({
                    "id": "finals:" + topic, "topics": [topic], "kind": "finals", "code": "",
                    "body_en": ", ".join(n for n in names[:4] if n), "body": "، ".join(n for n in names[:4] if n),
                    "url": finals_url,
                })
            for item in new_finals:
                if item["id"] in old_finals:
                    was = old_finals[item["id"]]
                    found = compare_dated(was, item, "final", topic, finals_url, title_of(item), today, "start")
                    if not found and item["date"] >= today and item.get("status") != "cancelled" and set(study_of(item)) - set(study_of(was)):
                        found = change("study:" + topic + ":" + item["id"], topic, finals_url + "-" + item["id"], "study",
                                       {lang: title_of(item) for lang in ("en", "ar")},
                                       {lang: KINDS[lang]["final"] + " · " + when_text(item["date"], item.get("start") or "", lang) for lang in ("en", "ar")})
                    if found:
                        news.append(found)
            for fid, was in old_finals.items():
                if fid and fid not in {f["id"] for f in new_finals} and (was.get("date") or "") >= today and was.get("status") != "cancelled":
                    what = {lang: KINDS[lang]["final"] + " · " + title_of(was) for lang in ("en", "ar")}
                    news.append(change("change:" + topic + ":" + fid, topic, finals_url, "cancelled", what,
                                       {lang: when_text(was["date"], was.get("start") or "", lang) for lang in ("en", "ar")}))

        # Announcements: new ones, and ones whose words or date changed
        old_news = {n.get("id"): n for n in old.get("announcements", [])}
        for item in new.get("announcements", []):
            if not item.get("id") or has_ended(item, now):
                continue
            chosen = item.get("stages") or ([item["stage"]] if item.get("stage") and item.get("stage") != "all" else stages)
            topics = [dept["id"] + "-" + s for s in chosen]
            text = (item.get("text") or item.get("body") or "")[:180]
            if item["id"] not in known:
                news.append({"id": "news:" + item["id"], "topics": topics, "kind": "announcement",
                             "title": item.get("title", ""), "body": text, "url": "#%s-news" % dept["id"]})
            elif item["id"] in old_news:
                was = old_news[item["id"]]
                if any((item.get(k) or "") != (was.get(k) or "") for k in ("title", "text", "body", "event")):
                    title = item.get("title", "")
                    news.append({"id": "news:" + item["id"], "topics": topics, "group": "", "kind": "change", "url": "#%s-news" % dept["id"],
                                 "title_en": CHANGES["en"]["news"].format(what=title), "title_ar": CHANGES["ar"]["news"].format(what=title),
                                 "body_en": text, "body": text})
    return news


def message_for(entry, lang):
    words = WORDS[lang]
    if entry["kind"] == "change":
        return {"title": entry["title_ar"] if lang == "ar" else entry["title_en"],
                "body": entry["body"] if lang == "ar" else entry["body_en"], "url": entry["url"]}
    if entry["kind"] == "announcement":
        return {"title": entry["title"], "body": entry["body"], "url": entry["url"]}
    if entry["kind"] == "date":
        return {"title": words[entry["date_kind"] if entry["date_kind"] in words else "other"].format(code=entry["code"]),
                "body": entry["body"] if lang == "ar" else entry["body_en"], "url": entry["url"]}
    if entry["kind"] == "finals":
        return {"title": words["finals"], "body": entry["body"] if lang == "ar" else entry["body_en"], "url": entry["url"]}
    if entry["kind"] == "cancel":
        return {"title": words["cancel"].format(code=entry["code"]), "body": entry["body"] if lang == "ar" else entry["body_en"], "url": entry["url"]}
    one, many = words[entry["kind"]]
    title = (one if entry["count"] == 1 else many).format(code=entry["code"], n=entry["count"])
    return {"title": title, "body": entry["body"] if lang == "ar" else entry["body_en"], "url": entry["url"]}


QUIET_MARK = "[no notification]"  # in a change's note: the admin chose not to notify students


def prepare():
    """Finds what to send, and keeps it for "notify". True when there is something."""
    if not (PUSH_URL and PUSH_SECRET and VAPID_PRIVATE and REPO):
        print("Notifications aren't set up (the OPELY_PUSH_URL, OPELY_PUSH_SECRET and OPELY_VAPID_PRIVATE secrets).")
        return False
    test = os.environ.get("TEST_MESSAGE", "").strip()
    if test:
        news = [{"id": "test", "topics": None, "kind": "announcement", "title": "Opely", "body": test, "url": ""}]
    elif QUIET_MARK in os.environ.get("COMMIT_MESSAGE", ""):
        # The admin turned "Notify students" off for this change (admin.html adds the mark to its note)
        print("Saved without notifying students, as the admin chose.")
        news = []
    else:
        news = find_news(os.environ.get("BEFORE", ""), os.environ.get("AFTER", ""))
    MESSAGES.write_text(json.dumps(news, ensure_ascii=False), encoding="utf-8")
    print("Found", len(news), "new thing(s) to tell students about.")
    return bool(news)


def helper(path, body=None):
    ask = urllib.request.Request(PUSH_URL + path, data=None if body is None else json.dumps(body).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + PUSH_SECRET, "Content-Type": "application/json",
                                          "User-Agent": "Opely"})
    with urllib.request.urlopen(ask, timeout=30) as answer:
        return json.loads(answer.read().decode("utf-8"))


def for_group(entry, topics):
    """A class of one group reaches that group, and the students of the stage who chose no group."""
    group = entry.get("group")
    if not group:
        return True
    stage = entry["topics"][0]
    chosen = [t for t in topics if t.startswith(stage + "-group-")]
    return not chosen or (stage + "-group-" + group) in chosen


def notify():
    from pywebpush import webpush, WebPushException  # installed by the job

    if not MESSAGES.exists() and not prepare():
        return
    news = json.loads(MESSAGES.read_text(encoding="utf-8"))
    if not news:
        return
    site = site_address()
    sent = gone = failed = 0
    forget = []
    after = ""
    while True:
        page = helper("/list" + ("?after=" + urllib.parse.quote(after) if after else ""))
        for row in page.get("subs", []):
            topics = set(row.get("topics", []))
            lang = "ar" if row.get("lang") == "ar" else "en"
            mine = [entry for entry in news if entry["topics"] is None or (topics.intersection(entry["topics"]) and for_group(entry, topics))]
            if not mine:
                continue
            if len(mine) > 3:  # a big save: one notification instead of many
                messages = [{"title": WORDS[lang]["many"].format(n=len(mine)),
                             "body": "، ".join(message_for(e, lang)["title"] for e in mine[:4]) if lang == "ar"
                             else ", ".join(message_for(e, lang)["title"] for e in mine[:4]), "url": ""}]
            else:
                messages = [message_for(entry, lang) for entry in mine]
            for message in messages:
                payload = dict(message, url=site + message["url"], lang=lang, tag=message["url"] or "opely")
                try:
                    webpush(row["subscription"], json.dumps(payload, ensure_ascii=False), vapid_private_key=VAPID_PRIVATE,
                            vapid_claims={"sub": "https://" + urllib.parse.urlparse(site).netloc}, ttl=3 * 24 * 3600, timeout=20)
                    sent += 1
                except WebPushException as error:
                    status = getattr(error.response, "status_code", 0)
                    if status in (404, 410):  # that phone or browser no longer has Opely's notifications
                        forget.append(row["subscription"]["endpoint"])
                        gone += 1
                        break
                    failed += 1
                    print("  could not send one:", status, str(error)[:200])
                except Exception as error:
                    failed += 1
                    print("  could not send one:", str(error)[:200])
        after = page.get("next")
        if not after:
            break
    for start in range(0, len(forget), 500):
        helper("/forget", {"endpoints": forget[start:start + 500]})
    print("Sent", sent, "notification(s);", gone, "old address(es) removed;", failed, "failed.")


if __name__ == "__main__":
    task = sys.argv[1] if len(sys.argv) > 1 else ""
    if task == "needs-converter":
        sys.exit(0 if waiting() else 1)
    elif task == "convert":
        convert()
    elif task == "needs-ocr-check":
        sys.exit(0 if unchecked_pdfs() else 1)
    elif task == "ocr-plan":
        sys.exit(0 if ocr_plan() else 1)
    elif task == "ocr":
        ocr()
    elif task == "tidy":
        tidy()
    elif task == "needs-notify":
        sys.exit(0 if prepare() else 1)
    elif task == "notify":
        notify()
    else:
        print(__doc__)
        sys.exit(2)
