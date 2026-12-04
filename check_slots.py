#!/usr/bin/env python3
"""Check tennis clubs for free slots and notify (ntfy push and/or email) when new ones appear.

Settings: config.json (edited by the phone app in docs/ or by hand).
Outputs:  state.json (slots already reported) and slots.json (what the app shows).
"""
import argparse, json, os, re, smtplib, ssl, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
UA = "Mozilla/5.0 (tennis-slot-watcher; personal use)"
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def http_get(url, json_mode=False):
    headers = {"User-Agent": UA}
    if json_mode:
        headers.update({"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        body = r.read().decode("utf-8")
    return json.loads(body) if json_mode else body


def hm(s):
    h, m = map(int, s.split(":"))
    return h * 60 + m


# ---------- eBuSy ----------
def ebusy_booking_url(club, day=None):
    url = f"{club['base_url'].rstrip('/')}/lite-module/{club.get('module', 1)}"
    return url + (f"?selectedDate={day:%m/%d/%Y}" if day else "")


def ebusy_courts(club):
    """{court_id: {"name": "Platz 1", "info": "Traglufthalle (Sandplatz)"}}"""
    html = http_get(ebusy_booking_url(club))
    courts = {}
    for cid, inner in re.findall(r'<th class="court[^"]*" data-id="(\d+)"[^>]*>(.*?)</th>', html, re.S):
        parts = [p.strip() for p in re.split(r"<[^>]+>", inner) if p.strip()]
        name = parts[0] if parts else f"Court {cid}"
        info = " ".join(p for p in parts[1:] if not re.fullmatch(r"P\d+", p))
        courts[int(cid)] = {"name": name, "info": info}
    if not courts:
        raise RuntimeError("could not read the court list (did the booking page change?)")
    return courts


def free_starts(busy, start, end, step, grid=30):
    """Start times (minutes) of free slots between bookings.

    Each gap between bookings is filled from its start in `step`-long slots, so a
    free hour that begins at :30 (e.g. 16:30-17:30) is found too. Gap starts are
    rounded up to the booking grid (`grid` minutes).
    """
    t = start
    out = []
    for s, e in sorted(busy) + [(end, end)]:
        gap_end = min(s, end)
        t = -(-t // grid) * grid  # round up to the grid
        while t + step <= gap_end:
            out.append(t)
            t += step
        t = max(t, e)
        if t >= end:
            break
    return out


def surface_label(info):
    """'Traglufthalle (Sandplatz)' -> 'Sand', 'Feste Halle (Hardcourt)' -> 'Hard', 'Indoor (Carpet)' -> 'Carpet'."""
    i = (info or "").lower()
    for words, label in ((("sand", "clay", "asche"), "Sand"), (("hard",), "Hard"),
                         (("teppich", "carpet", "granulat"), "Carpet"), (("rasen", "grass"), "Grass")):
        if any(w in i for w in words):
            return label
    return ""


def club_days(club, now):
    """The days this club is checked: today plus `days_ahead` days."""
    return [now.date() + timedelta(days=i) for i in range(int(club.get("days_ahead", 5)) + 1)]


def sheet_day(dt):
    """The booking-sheet day of a slot: slots from 00:00 to 01:59 belong to the day before."""
    return (dt - timedelta(hours=2)).date() if dt.hour < 2 else dt.date()


def week_offset(dt, now):
    """0 = this week (Mon–Sun, Berlin), 1 = next week, ..."""
    d, t = sheet_day(dt), now.date()
    return ((d - timedelta(days=d.weekday())) - (t - timedelta(days=t.weekday()))).days // 7


def ebusy_free_slots(club, now, days):
    courts = ebusy_courts(club)
    busy, fetched = {}, set()  # (date, court) -> [(start, end)] in minutes
    for d in days:
        if d in fetched:
            continue
        q = urllib.parse.urlencode({"timestamp": "", "selectedDate": d.strftime("%m/%d/%Y")})
        data = http_get(f"{ebusy_booking_url(club)}?{q}", json_mode=True)
        if "reservations" not in data:
            raise RuntimeError("unexpected answer from the booking system")
        for r in data["reservations"]:
            rd = datetime.strptime(r["date"], "%m/%d/%Y").date()
            fetched.add(rd)
            s, e = hm(r["fromTime"]), hm(r["toTime"])
            if e <= s:
                e += 24 * 60
            busy.setdefault((rd, r["court"]), []).append((s, e))
        fetched.add(d)

    step = int(club.get("slot_minutes", 60))
    start, end = hm(club.get("open_from", "06:00")), hm(club.get("open_until", "23:00"))
    if end <= start:
        end += 24 * 60
    slots = []
    for d in days:
        for cid, c in courts.items():
            for t in free_starts(busy.get((d, cid), []), start, end, step):
                begin = datetime.combine(d, datetime.min.time(), TZ) + timedelta(minutes=t)
                if begin <= now:
                    continue
                slots.append({"club": club["name"], "court": c["name"], "start": begin,
                              "surface": surface_label(c["info"]),
                              "minutes": step, "url": ebusy_booking_url(club, d)})
    return slots, [{"name": c["name"], "info": c["info"]} for c in courts.values()]


# ---------- GotCourts ----------
GOTCOURTS_API = "https://app-api.gotcourts.com/v1/prod"


def gotcourts_booking_url(club, day=None):
    return f"https://apps.gotcourts.com/newplayer/club/{club['club_id']}"


def gotcourts_free_slots(club, now, days):
    sport = club.get("sport", "tennis")
    courts, slots = {}, []
    for d in days:
        day_ts = int(datetime.combine(d, datetime.min.time(), TZ).timestamp())
        q = urllib.parse.urlencode({"day": day_ts, "flows": "ncc,syc,cll"})
        data = http_get(f"{GOTCOURTS_API}/slots/club/{club['club_id']}?{q}", json_mode=True)
        if "data" not in data or "courts" not in data["data"]:
            raise RuntimeError(f"unexpected answer from GotCourts ({data.get('responseCode')})")
        for c in data["data"]["courts"]:
            if c.get("sport") != sport:
                continue
            name = re.sub(r"^(Tennis\s+)?(Indoor\s+|Outdoor\s+)?", "", c["name"]).strip() or c["name"]
            surface = (c.get("surfaceType") or "").replace("_", " ").title()
            kind = (c.get("courtType") or "").title()
            courts[c["courtId"]] = {"name": name, "info": f"{kind} ({surface})" if surface else kind}
            for sl in c.get("slots", []):
                if sl.get("slotType") != "available":
                    continue
                begin = datetime.fromtimestamp(sl["startDateTime"], TZ)
                end = datetime.fromtimestamp(sl["endDateTime"], TZ)
                if begin <= now:
                    continue
                slots.append({"club": club["name"], "court": name, "start": begin,
                              "surface": surface_label(courts[c["courtId"]]["info"]),
                              "minutes": int((end - begin).total_seconds() // 60),
                              "url": gotcourts_booking_url(club, d)})
    if not courts:
        raise RuntimeError(f"no {sport} courts found for this club")
    return slots, list(courts.values())


ADAPTERS = {"ebusy": ebusy_free_slots, "gotcourts": gotcourts_free_slots}
BOOKING_URLS = {"ebusy": ebusy_booking_url, "gotcourts": gotcourts_booking_url}


# ---------- filtering / formatting ----------
def in_windows(minute_of_day, windows):
    for w in windows:
        a, b = (hm(x) for x in w.split("-"))
        if (a <= minute_of_day < b) if a < b else (minute_of_day >= a or minute_of_day < b):
            return True
    return False


def apply_filters(club, slots):
    """Keep only the courts chosen for this club (empty list = all courts)."""
    courts = set(club.get("courts") or [])
    return [s for s in slots if not courts or s["court"] in courts]


def wants_alert(cfg, s, now):
    """Is this slot in the alert weeks and alert times? Not set = every week / any time."""
    weeks = cfg.get("alert_weeks")
    if weeks is not None and week_offset(s["start"], now) not in weeks:
        return False
    times = cfg.get("alert_times") or {}
    windows = times.get("weekends" if s["start"].weekday() >= 5 else "weekdays") or []
    return not windows or in_windows(s["start"].hour * 60 + s["start"].minute, windows)


def key(s):
    return f"{s['club']}|{s['court']}|{s['start'].isoformat()}"


def fmt(s):
    st = s["start"]
    en = st + timedelta(minutes=s["minutes"])
    return f"{DAYS[st.weekday()]} {st.day}.{st.month} {st:%H:%M}–{en:%H:%M}  {s['court']}"


def group_text(slots):
    lines, cur = [], None
    for s in sorted(slots, key=lambda s: (s["club"], s["start"], s["court"])):
        if s["club"] != cur:
            cur = s["club"]
            lines.append(f"\n== {cur} ==")
        lines.append("  " + fmt(s))
    return "\n".join(lines).strip()


# ---------- notifications ----------
def send_push(title, body, click_url=None):
    """Push notification via ntfy (https://ntfy.sh). Topic comes from NTFY_TOPIC.

    Sent as JSON so emoji and other UTF-8 text in the title arrive intact.
    """
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    msg = {"topic": os.environ["NTFY_TOPIC"], "title": title, "message": body[:3800], "priority": 4}
    if click_url:
        msg["click"] = click_url
    req = urllib.request.Request(server, data=json.dumps(msg).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def push_lines(slots, limit=8):
    """'Fri 4.12 · 7h Hard', one line per start time and surface, '×2' for several courts."""
    groups = {}
    for s in sorted(slots, key=lambda s: s["start"]):
        groups.setdefault((s["start"], s.get("surface", "")), []).append(s)
    lines = []
    for (st, surface), same in groups.items():
        d = sheet_day(st)
        t = f"{st.hour}h" if st.minute == 0 else f"{st.hour}:{st.minute:02d}"
        line = f"{DAYS[d.weekday()]} {d.day}.{d.month} · {t}" + (f" {surface}" if surface else "")
        lines.append(line + (f" ×{len(same)}" if len(same) > 1 else ""))
    if len(lines) > limit:
        lines = lines[:limit] + [f"+ {len(lines) - limit} more"]
    return "\n".join(lines)


def push_title(club, n):
    name = club.get("short_name") or club["name"]
    return f"{club.get('icon', '🎾')} {name} · {n} new slot{'' if n == 1 else 's'}"


def send_email(subject, body, to):
    user, pw = os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"]
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, os.environ.get("EMAIL_TO") or to or user, subject
    msg.set_content(body)
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.send_message(msg)


def notify(cfg, new, current, errors):
    subject = f"{len(new)} new tennis slot(s) - " + ", ".join(sorted({s['club'] for s in new}))
    sent = False
    if os.environ.get("NTFY_TOPIC"):
        for club in cfg["clubs"]:  # one notification per club
            mine = [s for s in new if s["club"] == club["name"]]
            if mine:
                first = min(mine, key=lambda s: s["start"])
                send_push(push_title(club, len(mine)), push_lines(mine), first["url"])
                print(f"pushed {len(mine)} new slot(s) for {club['name']}")
        sent = True
    if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"):
        parts = [f"{len(new)} new free slot(s):\n", group_text(new)]
        if cfg.get("email", {}).get("include_all_free", True):
            parts += [f"\n\nAll free slots in your window ({len(current)}):\n", group_text(current)]
        if errors:
            parts += ["\n\nProblems during this check:\n" + "\n".join(errors)]
        send_email(subject, "\n".join(parts), cfg.get("email", {}).get("to"))
        sent = True
        print(f"emailed {len(new)} new slot(s)")
    if not sent:
        raise RuntimeError("no notification channel set up: add the NTFY_TOPIC secret (or SMTP_USER/SMTP_PASSWORD)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--slots", default="slots.json")
    ap.add_argument("--dry-run", action="store_true", help="print instead of notifying; write nothing")
    ap.add_argument("--from", dest="scope_from", help="quick check: first day (YYYY-MM-DD)")
    ap.add_argument("--to", dest="scope_to", help="quick check: last day (YYYY-MM-DD)")
    ap.add_argument("--club", dest="scope_club", help="quick check: only this club")
    args = ap.parse_args()
    if args.scope_from or args.scope_to or args.scope_club:
        return quick_check(args)

    cfg = json.loads(Path(args.config).read_text())
    now = datetime.now(TZ)
    state_path = Path(args.state)
    seen = set(json.loads(state_path.read_text())["free"]) if state_path.exists() else None

    current, errors, club_info = [], [], {}
    for club in cfg["clubs"]:
        if not club.get("enabled", True):
            continue
        try:
            slots, courts = ADAPTERS[club["type"]](club, now, club_days(club, now))
            current += apply_filters(club, slots)
            club_info[club["name"]] = {"courts": courts, "booking_url": BOOKING_URLS[club["type"]](club),
                                       "days_ahead": club.get("days_ahead")}
        except Exception as e:  # keep going with the other clubs
            errors.append(f"{club['name']}: {e}")
    if errors:
        print("ERRORS:\n" + "\n".join(errors), file=sys.stderr)

    cur_keys = {key(s) for s in current}
    new = [s for s in current if seen is None or key(s) not in seen]
    new_keys = {key(s) for s in new}
    alerts = [s for s in new if wants_alert(cfg, s, now)]
    paused = cfg.get("paused", False)

    if args.dry_run:
        print(f"{len(new)} new ({len(alerts)} in alert times), {len(current)} free in window\n" + group_text(alerts))
        return

    # Write what the app shows first, so it is up to date even if notifying fails
    write_slots(args.slots, cfg, now, now, paused, errors, club_info, current, new_keys)


    if alerts and not paused:
        notify(cfg, alerts, current, errors)
    elif paused:
        print("paused, no notifications")
    else:
        print(f"{len(new)} new slot(s), none in your alert times ({len(current)} free in window)")

    # Remember what was free, keeping old entries for clubs that failed this time
    failed = {e.split(":")[0] for e in errors}
    keep = {k for k in (seen or set()) if k.split("|")[0] in failed}
    state_path.write_text(json.dumps({"checked": now.isoformat(), "free": sorted(cur_keys | keep)}, indent=1) + "\n")

def write_slots(path, cfg, now, checked, paused, errors, club_info, free, new_keys):
    Path(path).write_text(json.dumps({
        "checked": checked.isoformat(timespec="seconds"),
        "updated": now.isoformat(timespec="seconds"),
        "paused": paused,
        "errors": errors,
        "clubs": club_info,
        "free": [{"club": s["club"], "court": s["court"], "start": s["start"].isoformat(timespec="minutes"),
                  "minutes": s["minutes"], "url": s["url"], "new": key(s) in new_keys,
                  "alert": wants_alert(cfg, s, now)}
                 for s in sorted(free, key=lambda s: (s["start"], s["club"], s["court"]))],
    }, ensure_ascii=False, indent=1) + "\n")


def quick_check(args):
    """Re-check only some days (and maybe one club) and update slots.json.

    No notifications and no change to state.json, so slots found here still
    notify at the next regular check, as usual.
    """
    cfg = json.loads(Path(args.config).read_text())
    now = datetime.now(TZ)
    first = datetime.strptime(args.scope_from, "%Y-%m-%d").date() if args.scope_from else now.date()
    last = datetime.strptime(args.scope_to, "%Y-%m-%d").date() if args.scope_to else date_max(cfg, now)
    seen = set(json.loads(Path(args.state).read_text())["free"]) if Path(args.state).exists() else set()
    old = json.loads(Path(args.slots).read_text()) if Path(args.slots).exists() else {}

    fresh, errors, scanned, club_info = [], [], {}, dict(old.get("clubs") or {})
    for club in cfg["clubs"]:
        if not club.get("enabled", True) or (args.scope_club and club["name"] != args.scope_club):
            continue
        days = [d for d in club_days(club, now) if first <= d <= last]
        if not days:
            continue
        scanned[club["name"]] = set(days)
        try:
            slots, courts = ADAPTERS[club["type"]](club, now, days)
            fresh += apply_filters(club, slots)
            club_info[club["name"]] = {"courts": courts, "booking_url": BOOKING_URLS[club["type"]](club),
                                       "days_ahead": club.get("days_ahead")}
        except Exception as e:
            errors.append(f"{club['name']}: {e}")
            scanned.pop(club["name"])  # keep the old results for a club that failed

    enabled = {c["name"] for c in cfg["clubs"] if c.get("enabled", True)}
    kept = []
    for o in old.get("free", []):
        start = datetime.fromisoformat(o["start"])
        if start <= now or o["club"] not in enabled or sheet_day(start) in scanned.get(o["club"], ()):
            continue
        kept.append({**o, "start": start})
    merged = kept + fresh
    new_keys = {key(s) for s in merged if key(s) not in seen}
    checked = datetime.fromisoformat(old["checked"]) if old.get("checked") else now
    write_slots(args.slots, cfg, now, checked, cfg.get("paused", False), errors or old.get("errors", []),
                club_info, merged, new_keys)
    in_scope = [s for s in fresh if key(s) in new_keys]
    print(f"quick check {first}..{last} {sorted(scanned)}: {len(fresh)} free, {len(in_scope)} new (no notification)")
    if errors:
        print("ERRORS:\n" + "\n".join(errors), file=sys.stderr)


def date_max(cfg, now):
    return max((d for c in cfg["clubs"] for d in club_days(c, now)), default=now.date())


if __name__ == "__main__":
    main()
