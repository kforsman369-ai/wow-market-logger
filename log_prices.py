import csv
import gzip
import io
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REALM_SLUG = "us-normal-alliance"
FACTION = "alliance"
RETENTION_DAYS = 35
LOCAL_TZ = ZoneInfo("America/Phoenix")

DB_PATH = Path("market_history.db")
GZ_PATH = Path("market_history.db.gz")


def parse_int(val) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def looks_like_csv(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return len(lines) > 10 and "," in lines[0] and not lines[0].lstrip().startswith("<")


def fetch_with_urllib(url: str) -> tuple[int, dict, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/csv,text/plain;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8-sig", errors="replace")
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        return err.code, dict(err.headers), body


def fetch_with_curl(url: str) -> tuple[int, str]:
    cmd = [
        "curl",
        "-sS",
        "-L",
        "--max-time",
        "30",
        "-H",
        "Accept: text/csv,text/plain;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: en-US,en;q=0.9",
        "-A",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "-w",
        "\n__HTTP_CODE__:%{http_code}",
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    out = res.stdout or ""
    if "\n__HTTP_CODE__:" in out:
        body, code_str = out.rsplit("\n__HTTP_CODE__:", 1)
        code = int(code_str.strip()) if code_str.strip().isdigit() else 0
        return code, body
    return 0, res.stderr or out


def download_csv_text() -> str:
    params = urllib.parse.urlencode({"realm": REALM_SLUG, "faction": FACTION})
    url = f"https://ahprice.com/api/v1/export/prices.csv?{params}"
    delays = (0, 6, 15)
    last_diag = ""

    for attempt, delay in enumerate(delays, start=1):
        if delay:
            print(f"Retrying in {delay}s (attempt {attempt}/{len(delays)})...")
            time.sleep(delay)

        try:
            code, headers, body = fetch_with_urllib(url)
            if code == 200 and looks_like_csv(body):
                print(f"Downloaded CSV via urllib on attempt {attempt} ({len(body):,} bytes)")
                return body
            hdr_lower = {k.lower(): v for k, v in headers.items()}
            diag = (
                f"urllib HTTP {code} | server={hdr_lower.get('server', '?')} "
                f"| cf-mitigated={hdr_lower.get('cf-mitigated', 'none')} "
                f"| retry-after={hdr_lower.get('retry-after', 'none')} "
                f"| body={body[:220].replace(chr(10), ' ')!r}"
            )
            print(diag)
            last_diag = diag
        except Exception as exc:
            last_diag = f"urllib exception: {exc}"
            print(last_diag)

        # Fallback to system curl (HTTP/2 + OpenSSL TLS stack)
        code, body = fetch_with_curl(url)
        if code == 200 and looks_like_csv(body):
            print(f"Downloaded CSV via curl on attempt {attempt} ({len(body):,} bytes)")
            return body
        diag = f"curl HTTP {code} | body={body[:220].replace(chr(10), ' ')!r}"
        print(diag)
        last_diag = diag

    raise RuntimeError(f"Failed to download ahprice CSV after retries -> {last_diag}")


def decompress_existing_db() -> None:
    if not GZ_PATH.exists():
        return
    try:
        with gzip.open(GZ_PATH, "rb") as f_in, DB_PATH.open("wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        print(f"Restored existing DB ({DB_PATH.stat().st_size / 1_048_576:.2f} MB uncompressed)")
    except Exception as exc:
        print(f"Warning: could not decompress existing DB ({exc}); starting fresh.")
        if DB_PATH.exists():
            DB_PATH.unlink()


def compress_db() -> None:
    with DB_PATH.open("rb") as f_in, gzip.open(GZ_PATH, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    print(f"Compressed DB -> {GZ_PATH.name} ({GZ_PATH.stat().st_size / 1_048_576:.2f} MB)")


def main() -> None:
    decompress_existing_db()
    csv_text = download_csv_text()

    now_ts = int(time.time())
    dt_local = datetime.fromtimestamp(now_ts, tz=LOCAL_TZ)
    dow = dt_local.strftime("%a")
    hour_local = dt_local.hour

    rows = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw in reader:
        norm = {k.strip().lower().replace(" ", "_"): v for k, v in raw.items() if k}
        item_id = parse_int(norm.get("item_id") or norm.get("id") or norm.get("itemid"))
        name = (norm.get("name") or norm.get("item_name") or norm.get("item") or "").strip()
        if item_id is None or not name:
            continue

        latest_c = parse_int(norm.get("latest_floor_copper") or norm.get("latest_low_copper") or norm.get("latest_price_copper"))
        tv_c = parse_int(norm.get("true_value_copper"))
        avg_c = parse_int(norm.get("market_avg_copper") or norm.get("market_average_copper"))
        samples = parse_int(norm.get("samples") or norm.get("snapshots"))

        rows.append((now_ts, dow, hour_local, item_id, name, latest_c, tv_c, avg_c, samples))

    if not rows:
        raise RuntimeError("Parsed 0 rows from prices.csv")

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_snapshots (
                snapshot_ts INTEGER NOT NULL,
                day_of_week TEXT NOT NULL,
                hour_local INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                latest_c INTEGER,
                true_value_c INTEGER,
                market_avg_c INTEGER,
                samples INTEGER,
                PRIMARY KEY (snapshot_ts, item_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hist_name ON price_snapshots(name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hist_dow ON price_snapshots(item_id, day_of_week)")

        conn.executemany(
            """
            INSERT OR IGNORE INTO price_snapshots
            (snapshot_ts, day_of_week, hour_local, item_id, name, latest_c, true_value_c, market_avg_c, samples)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

        cutoff_ts = now_ts - (RETENTION_DAYS * 86400)
        deleted = conn.execute("DELETE FROM price_snapshots WHERE snapshot_ts < ?", (cutoff_ts,)).rowcount
        conn.commit()

        if deleted > 0 or hour_local == 4:
            conn.execute("VACUUM")

        snaps, days = conn.execute(
            "SELECT COUNT(DISTINCT snapshot_ts), COUNT(DISTINCT date(snapshot_ts - 25200, 'unixepoch')) FROM price_snapshots"
        ).fetchone()
        print(f"Logged {len(rows):,} items ({dow} {hour_local:02d}:00 MST) | Total DB: {snaps} snapshots / {days} day(s)")
    finally:
        conn.close()

    compress_db()


if __name__ == "__main__":
    main()
