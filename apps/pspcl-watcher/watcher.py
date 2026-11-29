#!/usr/bin/env python3
import os, re, sys, json, time, pathlib
import urllib.request, http.cookiejar
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

BASE = "https://distribution.pspcl.in/returns/module.php?to=Feeders.viewPlannedShutdownsPrintFormat"

KEYWORDS = [
    k.strip().lower() for k in os.getenv("KEYWORDS", "").split(",") if k.strip()
]
LOOKAHEAD_WEEKS = int(os.getenv("LOOKAHEAD_WEEKS", "1"))  # 0 = default window only
STATE = pathlib.Path(os.getenv("STATE_FILE", "./seen.json"))
DISCORD_URL = os.getenv("DISCORD_WEBHOOK_URL")
UA = "Mozilla/5.0 (pspcl-outage-watcher; homelab)"

# Sr No | dd/mm/yyyy | area (free text, may be empty) | from | to
ROW = re.compile(
    r"^\s*(\d+)\s+(\d{2}/\d{2}/\d{4})\s*(.*?)\s*"
    r"(\d{1,2}:\d{2}\s*[AP]M)\s+(\d{1,2}:\d{2}\s*[AP]M)\s*$",
    re.I,
)


# ---------- notifications ----------
def notify(title, msg):
    print(f"[{title}]\n{msg}")
    if not DISCORD_URL:
        return
    text = f"**{title}**\n```\n{msg}\n```"
    if len(text) > 1990:  # Discord limit is 2000 chars
        text = text[:1980] + "\n...```"
    try:
        req = urllib.request.Request(
            DISCORD_URL,
            data=json.dumps({"content": text}).encode(),
            # Discord/Cloudflare rejects urllib's default User-Agent with a 403
            headers={"Content-Type": "application/json", "User-Agent": UA},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()  # success = HTTP 204
    except OSError as e:
        print(f"discord failed: {e}", file=sys.stderr)


# ---------- fetching ----------
def make_opener():
    # cookie jar: pagination appears to depend on server-side session state
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )


def fetch(opener, url, tries=3):
    for attempt in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with opener.open(req, timeout=30) as r:
                charset = r.headers.get_content_charset() or "utf-8"
                return r.read().decode(charset, errors="replace")
        except OSError:  # URLError, HTTPError, timeouts
            if attempt == tries:
                raise
            time.sleep(2 * attempt)


# ---------- parsing ----------
class RowParser(HTMLParser):
    """Collects text of innermost <tr>/<li> elements (skips wrappers)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.rows, self.alltext = [], [], []

    def _sep(self):
        # separator between tags so adjacent <td> cells don't glue together
        if self.stack:
            self.stack[-1]["text"].append(" ")
        self.alltext.append(" ")

    def handle_starttag(self, tag, attrs):
        if tag in ("tr", "li"):
            if self.stack:
                self.stack[-1]["child"] = True
            self.stack.append({"tag": tag, "child": False, "text": []})
        self._sep()

    def handle_endtag(self, tag):
        self._sep()
        if tag in ("tr", "li"):
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i]["tag"] == tag:
                    while len(self.stack) > i:
                        self._close(self.stack.pop())
                    break

    def handle_data(self, data):
        if self.stack:
            self.stack[-1]["text"].append(data)
        self.alltext.append(data)

    def _close(self, frame):
        if not frame["child"]:
            self.rows.append(" ".join("".join(frame["text"]).split()))

    def finish(self):
        self.close()
        while self.stack:
            self._close(self.stack.pop())


def parse(html):
    p = RowParser()
    p.feed(html)
    p.finish()
    rows = []
    for text in p.rows:
        m = ROW.match(text)
        if m:
            _, d, area, frm, to = m.groups()
            rows.append((d, area, frm.upper(), to.upper()))
    return rows, " ".join("".join(p.alltext).split())


def scrape_window(day):
    """Yield all parsed rows for one week window (all pages), fresh session per window."""
    opener = make_opener()
    url = BASE if day is None else f"{BASE}&day={day.isoformat()}"

    rows, text = parse(fetch(opener, url))
    m = re.search(r"Page\s+1\s*/\s*(\d+)", text)
    total_pages = int(m.group(1)) if m else 1

    yield from rows
    for p in range(2, total_pages + 1):
        yield from parse(fetch(opener, f"{url}&adodb_next_page={p}"))[0]


# ---------- state ----------
def load_seen():
    if not STATE.exists():
        return set()
    today, keep = date.today(), set()
    for k in json.loads(STATE.read_text()):
        try:
            if datetime.strptime(k.split("|")[0], "%d/%m/%Y").date() >= today:
                keep.add(k)  # prune past outages
        except ValueError:
            pass
    return keep


def main():
    if not KEYWORDS:
        raise RuntimeError("KEYWORDS is empty")
    seen = load_seen()
    today = date.today()
    total_rows = 0
    alerts = {}  # (date, from, to) -> set(areas)

    for w in range(LOOKAHEAD_WEEKS + 1):
        day = None if w == 0 else today + timedelta(days=7 * w)
        for d, area, frm, to in scrape_window(day):
            total_rows += 1
            if any(k in area.lower() for k in KEYWORDS):
                alerts.setdefault((d, frm, to), set()).add(area)

    if total_rows == 0:
        raise RuntimeError("0 rows parsed: site down or markup changed")

    new = []
    for (d, frm, to), areas in sorted(
        alerts.items(),
        key=lambda kv: (datetime.strptime(kv[0][0], "%d/%m/%Y"), kv[0][1]),
    ):
        key = f"{d}|{frm}|{to}"
        if key not in seen:
            seen.add(key)
            new.append(f"{d}  {frm} - {to}\n  " + "\n  ".join(sorted(areas)))

    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(sorted(seen)))

    if new:
        notify("PSPCL outage: " + ", ".join(KEYWORDS), "\n\n".join(new))
    else:
        print(f"nothing new ({total_rows} rows scanned)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify("PSPCL scraper error", repr(e))
        sys.exit(1)  # non-zero so k8s marks the Job failed
