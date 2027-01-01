"""Read the files YouTube Studio, Meta Business Suite and TikTok Studio export."""
from __future__ import annotations
import csv
import io
import math
import zipfile
from datetime import date, datetime, timedelta

from . import store

MAX_CSV = 30_000_000
DAYS = 57  # today and the 8 weeks before it

# Column name in the export -> our name. The first match wins.
COLUMNS = {
    "id": ("content", "post id", "video link"), "title": ("video title", "title", "description"),
    "published": ("video publish time", "publish time", "post time"), "seconds": ("duration", "duration (sec)"),
    # Impressions and views are different metrics; never substitute one for the other.
    "views": ("views", "total views", "plays"), "likes": ("likes", "total likes", "reactions"),
    "comments": ("comments", "total comments"), "shares": ("shares", "total shares"),
    "watched": ("average percentage viewed (%)",), "url": ("permalink", "video link"),
}
WHEN = ("%Y-%m-%d", "%b %d, %Y", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%B %d, %Y")


def number(text):
    try:
        n = float(text.replace(",", "").strip())
    except ValueError:
        return None
    return n if math.isfinite(n) else None


def when(text):
    for form in WHEN:
        try:
            t = datetime.strptime(text.strip(), form)
        except ValueError:
            continue
        return t.isoformat(timespec="minutes") if "%H" in form else t.date().isoformat()
    # TikTok leaves the year out ("July 16"): take the latest one that is not in the future.
    for year in (date.today().year, date.today().year - 1):
        try:
            d = datetime.strptime(f"{text.strip()} {year}", "%B %d %Y").date()
        except ValueError:
            continue
        if d <= date.today():
            return d.isoformat()
    return None


def csv_texts(raw: bytes) -> list[str]:
    if not raw.startswith(b"PK"):
        return [raw.decode("utf-8-sig")]
    out = []
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for info in z.infolist():
                if info.filename.lower().endswith(".csv"):
                    total += info.file_size
                    if total > MAX_CSV:
                        raise ValueError("The CSV files in that zip are too large.")
                    with z.open(info) as f:
                        data = f.read(MAX_CSV + 1)
                    if len(data) > MAX_CSV:
                        raise ValueError("That file is too large.")
                    out.append(data.decode("utf-8-sig"))
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
        raise ValueError("That zip file could not be opened.") from None
    return out


def platform_of(head: list[str]) -> str:
    return ("youtube" if "content" in head else "instagram" if "account username" in head else
            "facebook" if "page id" in head or "page name" in head else "tiktok" if "video link" in head else "")


def upsert(con, table: str, key: tuple, values: dict) -> None:
    """Newer numbers win; a column missing from this export keeps its old value."""
    second = "id" if table == "posts" else "day"
    cols = list(values)
    con.execute(
        f"INSERT INTO {table} (platform, {second}, {', '.join(cols)}) VALUES (?, ?{', ?' * len(cols)}) "
        f"ON CONFLICT (platform, {second}) DO UPDATE SET {', '.join(f'{c} = COALESCE(excluded.{c}, {c})' for c in cols)}",
        [*key, *values.values()])


def add_export(con, raw: bytes) -> dict:
    """Store one export (zip or csv). Returns the platform and how much was read."""
    got = {"platform": "", "videos": 0, "days": 0}
    try:
        for text in csv_texts(raw):
            lines = csv.reader(io.StringIO(text))
            head = [h.strip().lower() for h in next(lines, [])]
            where = platform_of(head)
            if where == "youtube" and "date" in head:
                continue  # Chart data: every video on every day, not needed
            if where:
                at = {c: next((head.index(n) for n in names if n in head), None) for c, names in COLUMNS.items()}
                if at["views"] is None:
                    raise ValueError("The file has no Views column.")
                if at["id"] is None:
                    raise ValueError("The file has no video or post ID column.")
                for r in lines:
                    if len(r) != len(head) or not r[at["id"]].strip():
                        continue
                    post = r[at["id"]].strip()
                    v = {}
                    for c, i in at.items():
                        if i is not None and c != "id":
                            v[c] = r[i].strip()[:500] if c in ("title", "url") else when(r[i]) if c == "published" else number(r[i])
                    if where == "facebook" and not v.get("title") and "description" in head:
                        v["title"] = r[head.index("description")].strip()[:500]
                    upsert(con, "posts", (where, post), v)
                    got["videos"] += post != "Total"
                got["platform"] = where
            elif "date" in head:
                at = {c: head.index(h) for h, c in (("views", "views"), ("subscribers", "followers")) if h in head}
                for r in lines if at else ():
                    if len(r) == len(head) and (d := when(r[head.index("date")])):
                        upsert(con, "gains", ("youtube", d[:10]), {c: number(r[i]) for c, i in at.items()})
                        got["days"] += 1
                        got["platform"] = "youtube"
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("That file could not be read as CSV.") from None
    if not got["videos"] and not got["days"]:
        raise ValueError("No numbers found. Use the export steps for your platform, with the site set to English.")
    return got


def history(gains: dict, total: float) -> dict:
    """Running totals that end at `total`, for the last DAYS days of `gains`."""
    end = date.fromisoformat(max(gains))
    span = min(DAYS, (end - date.fromisoformat(min(gains))).days + 2)
    values = [total]
    for back in range(span - 1):
        values.append(values[-1] - gains.get((end - timedelta(back)).isoformat(), 0))
    return {"end": end.isoformat(), "values": values[::-1]}


def between(points: dict) -> dict:
    """Daily gains from follower numbers typed in now and then."""
    out, days = {}, sorted(points)
    for a, b in zip(days, days[1:]):
        n = (date.fromisoformat(b) - date.fromisoformat(a)).days
        for i in range(1, n + 1):
            out[(date.fromisoformat(a) + timedelta(i)).isoformat()] = (points[b] - points[a]) / n
    return out


def series(con, platform: str) -> dict:
    out = {}
    posts = store.rows(con, "SELECT id, published, views FROM posts WHERE platform = ?", platform)
    total = next((p["views"] for p in posts if p["id"] == "Total"), None)
    posts = [p for p in posts if p["id"] != "Total"]
    for kind in ("views", "followers"):
        gains = {r[0]: r[1] for r in con.execute(
            f"SELECT day, {kind} FROM gains WHERE platform = ? AND {kind} IS NOT NULL", (platform,))}
        # Studio lists the newest days as 0 until they are counted.
        for d in sorted(gains, reverse=True)[:3]:
            if gains[d]:
                break
            del gains[d]
        if gains:
            out[kind] = history(gains, total if kind == "views" and total is not None else sum(gains.values()))
    typed = {r[0]: r[1] for r in con.execute("SELECT day, followers FROM counts WHERE platform = ?", (platform,))}
    if typed:
        last = typed[max(typed)]
        if "followers" in out:
            add = last - out["followers"]["values"][-1]
            out["followers"]["values"] = [v + add for v in out["followers"]["values"]]
        else:
            out["followers"] = history(between(typed) or {max(typed): 0}, last)
            out["followers"]["thin"] = len(typed) < 2
    by_day, view_day = {}, {}
    for p in posts:
        if p["published"]:
            d = p["published"][:10]
            by_day[d] = by_day.get(d, 0) + 1
            view_day[d] = view_day.get(d, 0) + (p["views"] or 0)
    if by_day:
        end = max([max(by_day)] + [s["end"] for s in out.values()])
        by_day.setdefault(end, 0)
        out["posts"] = history(by_day, sum(by_day.values()))
        if "views" not in out:  # no daily views in this export: count each post on the day it went out
            view_day.setdefault(end, 0)
            out["views"] = {**history(view_day, sum(view_day.values())), "by_post": True}
    return out


def together(parts: list[dict]) -> dict:
    """Add platforms up, for goals over all of them."""
    out = {}
    for kind in ("views", "followers", "posts"):
        have = [p[kind] for p in parts if kind in p]
        if have:
            end = max(date.fromisoformat(s["end"]) for s in have)
            size = max(len(s["values"]) for s in have)
            total = [0.0] * size
            for s in have:
                late = (end - date.fromisoformat(s["end"])).days
                v = s["values"] + [s["values"][-1]] * late
                v = ([v[0]] * size + v)[-size:]
                total = [a + b for a, b in zip(total, v)]
            out[kind] = {"end": end.isoformat(), "values": total}
    return out
