"""Resumable public filing index. One collector shares the interactive Codal rate limiter."""

import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import unicodedata
from contextlib import closing

from . import metrics, shape
from .client import UpstreamError
from .dates import TEHRAN_UTC_OFFSET, from_date, jdate, tehran_now
from .pacing import background
from .text import ascii_digits, match_key

log = logging.getLogger(__name__)


def _now():
    return int(tehran_now().replace(tzinfo=dt.timezone(TEHRAN_UTC_OFFSET)).timestamp())


def normalized(text):
    return match_key(unicodedata.normalize("NFKC", text)).translate(
        str.maketrans("", "", "\u202a\u202b\u202c\u202d\u202e٬,")
    )


def connect():
    db = sqlite3.connect(os.environ["IRAN_BOURSE_CODAL_DB"], timeout=2)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS scans(day TEXT PRIMARY KEY, page INTEGER DEFAULT 1,
      expected INTEGER, retry INTEGER DEFAULT 0, error TEXT, checked INTEGER);
    CREATE TABLE IF NOT EXISTS filings(trace INTEGER PRIMARY KEY, day TEXT, symbol TEXT,
      published TEXT,title TEXT,raw TEXT);
    CREATE INDEX IF NOT EXISTS by_day ON filings(day,symbol);
    CREATE TABLE IF NOT EXISTS evidence(trace INTEGER, part TEXT, priority INTEGER,
      attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, error TEXT,
      payload TEXT, normalized TEXT, updated INTEGER, PRIMARY KEY(trace,part));
    CREATE INDEX IF NOT EXISTS pending ON evidence(priority,retry) WHERE payload IS NULL;
    CREATE INDEX IF NOT EXISTS evidence_health ON evidence(
        part,trace,error,attempts,updated,(payload IS NOT NULL),
        CASE WHEN json_valid(payload) THEN json_extract(payload,'$.pages') END);
    CREATE INDEX IF NOT EXISTS attachment_formats ON evidence(
        part,trace,error,CASE WHEN json_valid(payload) THEN
          coalesce(json_extract(payload,'$.format'),json_extract(payload,'$.text_method')) END)
        WHERE part GLOB 'pdf:*:1' AND part NOT GLOB 'pdf:0:*';
    CREATE INDEX IF NOT EXISTS evidence_jobs ON evidence(trace,part,priority,retry,error)
        WHERE (payload IS NULL OR error NOT IN ('index_limit','unreadable')) AND attempts<3;
    CREATE TABLE IF NOT EXISTS collection_state(id INTEGER PRIMARY KEY, resume_documents INTEGER);
    """)
    return db


def enqueue(db, trace, part, priority):
    db.execute(
        "INSERT OR IGNORE INTO evidence(trace,part,priority) VALUES(?,?,?)", (trace, part, priority)
    )


def ingest(db, day, page, data, now):
    rows, total, pages = data["Letters"], data["Total"], data["Page"]
    if (
        data.get("IsAttacker")
        or not isinstance(rows, list)
        or not isinstance(total, int)
        or not isinstance(pages, int)
        or total < 0
        or (total and (not rows or pages < page))
        or len(rows) > total
    ):
        raise ValueError("invalid listing schema")
    with db:
        for row in rows:
            trace = row["TracingNo"]
            published = ascii_digits(row["PublishDateTime"])
            if (
                not isinstance(trace, int)
                or trace <= 0
                or not published.startswith(day + " ")
                or not row["Title"]
            ):
                raise ValueError("invalid filing identity or date")
            register(db, row, published)
        seen = db.execute("SELECT count(*) FROM filings WHERE day=?", (day,)).fetchone()[0]
        last = page >= pages
        error = "count_mismatch" if last and seen != total else None
        today = tehran_now().date()
        delay = 1800 if error or day == jdate(from_date(today)) else 86400
        if not error and day < jdate(from_date(today - dt.timedelta(days=1))):
            delay = 2147483647
        db.execute(
            """INSERT OR REPLACE INTO scans VALUES(?,?,?,?,?,?)""",
            (day, 1 if last else page + 1, total, now + delay if last else 0, error, now),
        )


def register(db, row, published):
    trace = row["TracingNo"]
    db.execute(
        "INSERT OR IGNORE INTO filings VALUES(?,?,?,?,?,?)",
        (
            trace,
            published[:10],
            match_key(row.get("Symbol")),
            published,
            row["Title"],
            json.dumps(row, ensure_ascii=False),
        ),
    )
    for key, part, priority in (
        ("HasHtml", "report", 0),
        ("HasAttachment", "files", 1),
        ("HasExcel", "excel", 4),
        ("HasPdf", "pdf:0:1", 5),
    ):
        if row.get(key):
            enqueue(db, trace, part, priority)


async def discover(db, b, day, page):
    now = _now()
    try:
        data = await b.api.codal_search(FromDate=day, ToDate=day, PageNumber=page)
        ingest(db, day, page, data, now)
        await b._remember_letters(data["Letters"])
    except Exception as exc:
        with db:
            db.execute(
                "UPDATE scans SET retry=?,error=? WHERE day=?",
                (
                    now + max(900, getattr(exc, "retry_after", 0)),
                    str(
                        getattr(exc, "reason", None)
                        or getattr(exc, "status", None)
                        or type(exc).__name__
                    ),
                    day,
                ),
            )
        raise


async def extract(b, row, part):
    trace = row["TracingNo"]
    if (part == "report" or part.startswith("sheet:")) and not re.fullmatch(
        r"(?:https://(?:www\.)?codal\.ir)?/?Reports/Decision\.aspx\?LetterSerial=[\w%+=/&-]+",
        row.get("Url") or "",
    ):
        raise ValueError("unexpected report route")
    await b._remember_letters([row])
    children = []
    if part == "files":
        doc, _ = await b.codal_attachment(trace, None, 1)
        if not doc["files"]:
            raise ValueError("empty attachment list")
        children = [(f"pdf:{i}:1", 2) for i in range(1, len(doc["files"]) + 1)]
    elif part == "report" or part.startswith("sheet:"):
        doc = await b.codal_letter(
            trace, None if part == "report" else int(part.split(":")[1]), for_index=True
        )
        if not (doc.get("text") or doc.get("tables") or doc.get("sheets")):
            raise ValueError("unrecognized report")
        if part == "report":
            children = [
                (f"sheet:{s['sheet']}", 3)
                for s in doc.get("sheets", [])
                if s["sheet"] != doc.get("sheet")
            ]
    elif part == "excel":
        data = await b.api.report_file(row, True)
        try:
            doc = await asyncio.to_thread(shape.workbook_cells, data)
        except Exception as exc:
            reason = "empty_excel_export" if str(exc) == "empty_excel_export" else "invalid_workbook"
            b.http.codal.outcome("excel.codal.ir", reason)
            raise UpstreamError("No verified Excel cells", reason=reason) from exc
        b.http.codal.outcome("excel.codal.ir", "valid")
        doc["url"] = row["ExcelUrl"]
    elif part.startswith("pdf:"):
        from .service import _pdf_page

        _, idx, page = part.split(":")
        if idx == "0":
            data = await b.api.report_file(row, False)
            async with b._render_lock:
                pages, image, text = await asyncio.to_thread(_pdf_page, data, int(page), True, 250000)
            doc = {
                "page": int(page),
                "pages": pages,
                "url": "https://codal.ir/" + row["PdfUrl"].lstrip("/"),
                **text,
            }
        else:
            doc, image = await b.codal_attachment(trace, int(idx), int(page), for_index=True)
        if image is not None:
            doc["image_sha256"] = hashlib.sha256(image).hexdigest()
        if doc["pages"] > int(page):
            children = [(f"pdf:{idx}:{int(page) + 1}", 3)]
    else:
        raise ValueError("unsupported format")
    return doc, children


async def process(db, b, job):
    trace, part, raw = job
    now = _now()
    try:
        if part == "predecessor":
            prior = json.loads(
                db.execute(
                    "SELECT payload FROM evidence WHERE trace=? AND part='report'", (trace,)
                ).fetchone()[0]
            )
            refs = prior["disclosure"]["references"]
            n = refs.get("amends") or refs["previous_tracing_no"]
            row = await b._codal_row(n)
            published = ascii_digits(row["PublishDateTime"])
            issuer = match_key(row.get("Symbol"))
            if (
                not issuer
                or issuer != match_key(json.loads(raw).get("Symbol"))
                or published > prior["published"]
            ):
                raise ValueError("unverified predecessor")
            with db:
                register(db, row, published)
                db.execute("DELETE FROM evidence WHERE trace=? AND part='predecessor'", (trace,))
            return
        doc, children = await extract(b, json.loads(raw), part)
        refs = doc.get("disclosure", {}).get("references", {})
        previous = refs.get("amends") or refs.get("previous_tracing_no")
        if (
            part == "report"
            and isinstance(previous, int)
            and previous > 0
            and not db.execute("SELECT 1 FROM filings WHERE trace=?", (previous,)).fetchone()
        ):
            children.append(("predecessor", 2))
        body = json.dumps(doc, ensure_ascii=False)
        if len(body) > 2_000_000:
            raise ValueError("oversized document")
        warning = (
            "index_limit"
            if doc.get("truncated") or any(t.get("rows_cut") for t in doc.get("tables", []))
            else None
        )
        if part.startswith("pdf:") and not (doc.get("text") or doc.get("cells")):
            warning = "unreadable"
        if doc.get("unavailable_cells") or doc.get("text_method") == "partial_pdf_text":
            warning = "index_limit"
        with db:
            for name, priority in children:
                enqueue(db, trace, name, priority)
            db.execute(
                "UPDATE evidence SET payload=?,normalized=?,error=?,updated=? WHERE trace=? AND part=?",
                (body, normalized(body), warning, now, trace, part),
            )
    except sqlite3.Error:
        raise
    except Exception as exc:
        status = getattr(exc, "status", None)
        resume = _now() + max(
            900, getattr(exc, "retry_after", 0)
        )
        reason = getattr(exc, "reason", None) or status or type(exc.__cause__ or exc).__name__
        with db:
            if reason == "empty_excel_export":
                db.execute("UPDATE evidence SET priority=0 WHERE trace=? AND (part='report' OR part LIKE 'sheet:%')",
                           (trace,))
            db.execute(
                """UPDATE evidence SET attempts=attempts+?,retry=?,error=?,updated=?
            WHERE trace=? AND part=?""",
                (
                    int(status not in (403, 429)),
                    resume,
                    str(reason),
                    now,
                    trace,
                    part,
                ),
            )
            if status in (403, 429):
                db.execute("INSERT OR REPLACE INTO collection_state VALUES(1,?)", (resume,))
        log.warning("codal collection trace=%s part=%s reason=%s", trace, part, reason)


# A None turn serves the oldest eligible job, including predecessor lookups.
DOCUMENT_TURNS = (
    "report",
    "sheet",
    "report",
    "excel",
    "report_pdf",
    "report",
    "files",
    "report",
    "attachment",
    None,
)

PART_KIND = """CASE WHEN part LIKE 'pdf:0:%' THEN 'report_pdf'
    WHEN part LIKE 'pdf:%' THEN 'attachment'
    WHEN part LIKE 'sheet:%' THEN 'sheet' ELSE part END"""


def next_document(db, now, turn):
    kind = DOCUMENT_TURNS[turn % len(DOCUMENT_TURNS)]
    return db.execute(
        f"""SELECT trace,part,raw FROM evidence INDEXED BY evidence_jobs JOIN filings USING(trace)
        WHERE (payload IS NULL OR error NOT IN ('index_limit','unreadable'))
        AND retry<=:now AND attempts<3
        AND NOT EXISTS (SELECT 1 FROM collection_state WHERE resume_documents>:now)
        ORDER BY CASE WHEN :kind IS NULL THEN evidence.rowid
                      WHEN priority<0 THEN -1
                      WHEN {PART_KIND}=:kind THEN 0 ELSE 1 END,
                 CASE WHEN error='truncated' THEN -1
                      WHEN part LIKE 'pdf:%' AND part NOT LIKE 'pdf:%:1' THEN 0
                      ELSE priority END,
                 published DESC, evidence.rowid LIMIT 1""",
        {"now": now, "kind": kind},
    ).fetchone()


async def tick(db, b, step, document_turn=0):
    now = _now()
    today = tehran_now().date()
    with db:
        if step % 120 == 0:
            db.execute("""UPDATE evidence SET attempts=2 WHERE attempts>=3 AND payload IS NULL
                AND retry<=? AND updated<=? AND error IN
                ('timeout','ReadTimeout','ConnectTimeout','ReadError','502','503','504')""",
                       (now, now - 86400))
        if step == 0:
            db.execute("CREATE TABLE IF NOT EXISTS index_repairs(name TEXT PRIMARY KEY)")
            if db.execute(
                "INSERT OR IGNORE INTO index_repairs VALUES('office_html_pdf_tail')"
            ).rowcount:
                db.execute("""UPDATE evidence SET attempts=0,priority=1
                    WHERE payload IS NULL AND (part='excel' OR part='pdf:0:1')
                    AND error='UpstreamError'""")
            if db.execute("INSERT OR IGNORE INTO index_repairs VALUES('attachment_formats_v2')").rowcount:
                db.execute("""UPDATE evidence SET attempts=0, priority=1, error='truncated'
                    WHERE part LIKE 'pdf:%' AND error IN ('invalid_pdf','index_limit','UpstreamError')""")
                db.execute("""UPDATE evidence SET attempts=0,priority=1
                    WHERE part='excel' AND payload IS NULL AND error IN ('ReadError','ValueError','invalid_workbook')""")
            if db.execute("INSERT OR IGNORE INTO index_repairs VALUES('short_native_text')").rowcount:
                db.execute("""UPDATE evidence SET attempts=0,error='truncated'
                    WHERE part LIKE 'pdf:%' AND error='unreadable'""")
            # Revisit old auditor covers whose links to financial sheets were omitted.
            db.execute("""UPDATE evidence SET error='truncated' WHERE part='report'
                AND error IS NULL AND payload IS NOT NULL AND json_type(payload,'$.text')='text'
                AND json_type(payload,'$.sheets') IS NULL AND json_type(payload,'$.disclosure') IS NULL
                AND trace IN (SELECT trace FROM filings WHERE title LIKE '%مالی%')""")
        last = db.execute("SELECT max(checked) FROM scans").fetchone()[0]
        missed = (
            (
                today
                - (
                    dt.datetime.fromtimestamp(last, dt.timezone.utc)
                    + dt.timedelta(hours=3, minutes=30)
                ).date()
            ).days
            if last
            else 0
        )
        for i in range(max(3, missed + 1)):
            db.execute(
                "INSERT OR IGNORE INTO scans(day) VALUES(?)",
                (jdate(from_date(today - dt.timedelta(days=i))),),
            )
    recent = jdate(from_date(today - dt.timedelta(days=2)))
    scan = (
        db.execute(
            "SELECT day,page FROM scans WHERE retry<=? ORDER BY day DESC LIMIT 1", (now,)
        ).fetchone()
        if not last or now - last >= 15
        else None
    )
    historical = scan and scan[0] < recent
    if historical and db.execute("SELECT count(*) FROM evidence INDEXED BY evidence_jobs "
                                 "WHERE (payload IS NULL OR error NOT IN ('index_limit','unreadable')) "
                                 "AND attempts<3").fetchone()[0] >= 3000:
        scan = None
    job = None if scan and step % (20 if historical else 3) == 0 else next_document(db, now, document_turn)
    if scan and not job:
        try:
            await discover(db, b, *scan)
        except (UpstreamError, ValueError, KeyError, TypeError) as exc:
            # The search service and report host have independent throttles.
            with db:
                db.execute(
                    "UPDATE scans SET retry=max(retry,?)",
                    (now + max(900, getattr(exc, "retry_after", 0)),),
                )
            log.warning(
                "codal listing paused day=%s page=%s reason=%s",
                *scan,
                getattr(exc, "reason", None) or getattr(exc, "status", None) or type(exc).__name__,
            )
    elif job:
        key = (job[0], job[1])
        if key not in _running:
            _running.add(key)
            try:
                await process(db, b, job)
            finally:
                _running.remove(key)
    return (5 if scan or job else 15), document_turn + int(job is not None)


_collector_status = {}


def _prepare():
    today = tehran_now().date()
    start = today.replace(year=today.year - 5, day=28 if (today.month, today.day) == (2, 29) else today.day)
    with closing(connect()) as db, db:
        db.executemany("INSERT OR IGNORE INTO scans(day) VALUES(?)",
                       ((jdate(from_date(today - dt.timedelta(days=i))),)
                        for i in range((today - start).days + 1)))


async def collect(b):
    failures = 0
    _collector_status.clear()
    background.set(True)
    step = 0
    document_turn = 0
    while True:
        try:
            if (
                shutil.disk_usage(
                    os.path.dirname(os.path.abspath(os.environ["IRAN_BOURSE_CODAL_DB"]))
                ).free
                < 1024**3
            ):
                raise OSError("Low free space")
            if step == 0:
                await asyncio.to_thread(_prepare)
            # Leave gaps between interactive sheet reads free, with bounded deferral.
            for _ in range(15):
                if not metrics.interactive_read():
                    break
                _collector_status.update(state="yielding")
                await asyncio.sleep(2)
            _collector_status.update(state="working", started=_now(), retry_at=None)
            with closing(connect()) as db:
                delay, document_turn = await tick(db, b, step, document_turn)
                delay = max(delay, 5 * b.http.codal.factor)
            step += 1
            failures = 0
            _collector_status.update(state="waiting", ticks=step, last_success=_now(),
                                     failures=0, reason=None)
        except Exception as exc:
            failures += 1
            code = getattr(exc, "sqlite_errorcode", 0) or 0
            locked = code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            delay = min(300, 5 * 2 ** min(failures - 1, 6)) if locked else 900
            reason = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
            _collector_status.update(state="paused", reason=reason, failures=failures,
                                     retry_at=_now() + delay)
            log.warning("codal collector paused reason=%s retry_s=%d failures=%d", reason, delay, failures)
        await asyncio.sleep(delay)


def health():
    alerts = []
    result = {"alerts": alerts, "collector": _collector_status.copy()}
    if result["collector"].get("state") == "paused":
        alerts.append("collector_paused")
    now = _now()
    if os.getenv("IRAN_BOURSE_CODAL_DB"):
        with closing(connect()) as db:
            result["documents_paused_until"] = db.execute(
                "SELECT max(resume_documents) FROM collection_state"
            ).fetchone()[0]
            result["monthly_coverage"] = [dict(r) for r in db.execute("""
                WITH counts AS (SELECT day,count(*) n FROM filings GROUP BY day)
                SELECT substr(day,1,7) month,count(*) days,count(checked) started,
                  count(*) FILTER(WHERE error IS NULL AND page=1 AND expected=coalesce(n,0)
                    AND retry>0) reconciled_days,
                  count(error) listing_errors,sum(coalesce(n,0)) filings
                FROM scans LEFT JOIN counts USING(day) GROUP BY month ORDER BY month DESC""")]
            result["index_bytes"] = (db.execute("PRAGMA page_count").fetchone()[0]
                                     * db.execute("PRAGMA page_size").fetchone()[0])
            months = {m["month"]: m for m in result["monthly_coverage"]}
            for month, jobs, clean in db.execute("""
                SELECT substr(day,1,7),count(*),
                    count(*) FILTER(WHERE payload IS NOT NULL AND error IS NULL)
                FROM evidence INDEXED BY evidence_health JOIN filings USING(trace) GROUP BY 1"""):
                if month in months:
                    months[month].update(discovered_parts=jobs, clean_parts=clean)
            result["queue"] = [dict(r) for r in db.execute(f"""
                SELECT {PART_KIND} kind,min(day) oldest_day,
                   sum(retry<=?) ready,sum(retry>?) deferred
                FROM evidence INDEXED BY evidence_jobs JOIN filings USING(trace)
                WHERE (payload IS NULL OR error NOT IN ('index_limit','unreadable')) AND attempts<3
                GROUP BY kind""", (now, now))]
            result["issues_by_reason"] = [dict(r) for r in db.execute(f"""
                SELECT {PART_KIND} kind,error,count(*) jobs,sum(attempts>=3) exhausted
                FROM evidence INDEXED BY evidence_health WHERE error IS NOT NULL
                GROUP BY kind,error ORDER BY jobs DESC LIMIT 50""")]
            result["days"] = [
                dict(r)
                for r in db.execute("""SELECT scans.*,count(trace) discovered
                FROM scans LEFT JOIN filings USING(day) WHERE checked IS NOT NULL OR error IS NOT NULL
                GROUP BY day ORDER BY day DESC LIMIT 10""")
            ]
            result["documents"] = [
                dict(r)
                for r in db.execute(
                    f"""SELECT {PART_KIND} kind,
                    count(*) total,sum(payload IS NOT NULL) AS [indexed],count(error) issues,
                    sum(attempts>=3) exhausted, max(updated) last_attempt,
                    count(*) FILTER (WHERE payload IS NOT NULL AND error IS NULL
                        AND updated BETWEEN ? AND ?) clean_last_hour
                    FROM evidence INDEXED BY evidence_health GROUP BY kind""",
                    (now - 3600, now),
                )
            ]
            # Pages are queued incrementally. A fully drained queue need not mean a full PDF.
            result["pdf_files"] = [
                dict(r)
                for r in db.execute("""WITH pages AS (
                    SELECT trace, substr(part,5,instr(substr(part,5),':')-1) AS file_id,
                        CAST(substr(part,5+instr(substr(part,5),':')) AS INTEGER) AS page_no,
                        CASE WHEN json_valid(payload) THEN json_extract(payload,'$.pages') END AS pages,
                        error
                    FROM evidence INDEXED BY evidence_health WHERE part LIKE 'pdf:%'
                ), files AS (
                    SELECT trace,file_id,count(pages) AS indexed_pages,
                        count(*)=count(pages) AND min(pages)=max(pages) AND max(pages)=count(*)
                        AND min(page_no)=1 AND max(page_no)=count(*) AND count(error)=0 AS complete
                    FROM pages GROUP BY trace,file_id
                )
                SELECT CASE file_id WHEN '0' THEN 'report_pdf' ELSE 'attachment' END kind,
                    count(*) known, sum(indexed_pages>0) started, sum(complete) complete
                FROM files GROUP BY kind""")
            ]
            result["attachment_formats"] = [dict(r) for r in db.execute("""
                SELECT coalesce(CASE WHEN json_valid(payload) THEN
                  coalesce(json_extract(payload,'$.format'),json_extract(payload,'$.text_method')) END,
                  'unknown') format_or_legacy_method, count(*) files
                FROM evidence INDEXED BY attachment_formats
                WHERE part GLOB 'pdf:*:1' AND part NOT GLOB 'pdf:0:*' GROUP BY 1""")]
            result["examples"] = [
                dict(r)
                for r in db.execute("""SELECT trace,part,error,attempts FROM evidence INDEXED BY evidence_health
                WHERE error IS NOT NULL ORDER BY updated DESC LIMIT 10""")
            ]
            if (result["documents_paused_until"] or 0) > now:
                alerts.append("document_cooldown")
            if any(d["listing_errors"] for d in result["monthly_coverage"]):
                alerts.append("listing_error")
            if any(d["issues"] for d in result["documents"]):
                alerts.append("extraction_issues")
            if any(d["indexed"] < d["total"] for d in result["documents"]):
                alerts.append("pending_evidence")
            if not any((d["checked"] or 0) > now - 7200 for d in result["days"]):
                alerts.append("discovery_stale_or_starting")
    path = os.getenv("IRAN_BOURSE_SNAPSHOT")
    if path and os.path.isfile(path):
        from pathlib import Path

        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_checks'").fetchone():
                result["history"] = [
                    dict(r)
                    for r in db.execute("""SELECT target,status,count(*) instruments,
                    max(checked_utc) last_checked FROM archive_checks GROUP BY target,status ORDER BY target DESC LIMIT 15""")
                ]
                result["outstanding"] = db.execute(
                    "SELECT count(*) FROM sync_queue WHERE attempts<3 OR retry>0"
                ).fetchone()[0]
                result["history_due"] = db.execute(
                    "SELECT count(*) FROM sync_queue WHERE (attempts<3 OR retry>0) AND retry<=?", (now,)
                ).fetchone()[0]
                if "reason" in {r[1] for r in db.execute("PRAGMA table_info(archive_checks)")}:
                    result["history_gaps"] = [
                        dict(r) for r in db.execute("""
                        SELECT coalesce(reason,'unclassified') reason,count(*) instruments,
                            min(nullif(retry,0)) next_retry FROM archive_checks
                        JOIN sync_queue USING(ins_code) WHERE status!='checked' GROUP BY reason""")
                    ]
                if result.get("history_gaps") or any(r["status"] != "checked" for r in result["history"]):
                    alerts.append("history_gaps")
                if (
                    not result["history"]
                    or result["history"][0]["target"]
                    < (tehran_now().date() - dt.timedelta(days=4)).isoformat()
                ):
                    alerts.append("history_stale_or_starting")
    result["note"] = (
        "Jalali listing days. Times are Unix seconds unless UTC. Discovery counts do not certify document coverage. PDF counts are pages discovered so far."
    )
    return result


_running = set()
_recoveries = {}
RECOVERY_SECONDS = 30


async def _recover(b, trace, part):
    if not re.fullmatch(r"report|excel|files|sheet:[0-9]{1,6}|pdf:[0-9]{1,6}:[1-9][0-9]{0,5}", part):
        return "unsupported_part"
    with closing(connect()) as db:
        if db.execute("SELECT 1 FROM collection_state WHERE resume_documents>?", (_now(),)).fetchone():
            return "deferred"
        if not db.execute("SELECT 1 FROM filings WHERE trace=?", (trace,)).fetchone():
            row = await b._codal_row(trace)
            if row["TracingNo"] != trace:
                return "identity_mismatch"
            with db:
                register(db, row, ascii_digits(row["PublishDateTime"]))
        prerequisites = []
        if part.startswith("sheet:"):
            prerequisites.append("report")
        elif part.startswith("pdf:"):
            _, idx, number = part.split(":")
            if idx != "0":
                prerequisites.append("files")
            if number != "1":
                prerequisites.append(f"pdf:{idx}:1")
        for name in [*prerequisites, part]:
            key = (trace, name)
            while key in _running:
                await asyncio.sleep(0.2)
            job = db.execute("""SELECT trace,part,raw,payload IS NOT NULL AS ready,error,
                attempts,retry FROM evidence JOIN filings USING(trace) WHERE trace=? AND part=?""",
                key).fetchone()
            if not job and name == part and part.startswith("pdf:") and int(number) > 1:
                first = db.execute("SELECT json_extract(payload,'$.pages') FROM evidence "
                                   "WHERE trace=? AND part=?", (trace, f"pdf:{idx}:1")).fetchone()
                if first and isinstance(first[0], int) and int(number) <= first[0]:
                    with db:
                        enqueue(db, trace, part, -1)
                    job = db.execute("""SELECT trace,part,raw,0 AS ready,NULL AS error,0 AS attempts,0 AS retry FROM evidence
                        JOIN filings USING(trace) WHERE trace=? AND part=?""", key).fetchone()
            if not job:
                return "not_discovered"
            if job["ready"] and not job["error"]:
                continue
            if name != part and job["ready"]:
                continue
            if job["attempts"] >= 3 or job["error"] in ("index_limit", "unreadable"):
                return job["error"] or "exhausted"
            with db:
                db.execute("UPDATE evidence SET priority=-1 WHERE trace=? AND part=?", key)
            if job["retry"] > _now() or db.execute(
                    "SELECT 1 FROM collection_state WHERE resume_documents>?", (_now(),)).fetchone():
                return "deferred"
            _running.add(key)
            try:
                await process(db, b, job[:3])
            finally:
                _running.remove(key)
            error = db.execute("SELECT error FROM evidence WHERE trace=? AND part=?", key).fetchone()[0]
            if error:
                return error
    return "recovered"


async def recover_filing(b, trace, part, offset, previous):
    async def inspect():
        return await asyncio.to_thread(inspect_filing, trace, part, offset, previous)

    out = await inspect()
    if out.get("status") == "disabled" or os.getenv("IRAN_BOURSE_COLLECT") != "1":
        return out
    keys = [(v["tracing_no"], part) for v in out["versions"]
            if any(p["part"] == part and not p["indexed"] for p in v["parts"])]
    if previous and out.get("missing_trace") == trace and previous != trace:
        keys.append((previous, part))
    if out.get("missing_trace"):
        keys.append((out["missing_trace"], part))
    if out.get("part_status") == "not_indexed":
        keys.insert(0, (trace, part))
    if not keys:
        return out
    tasks = {}
    for key in dict.fromkeys(keys):
        if key not in _recoveries and len(_recoveries) < 4:
            task = asyncio.create_task(_recover(b, *key))
            _recoveries[key] = task

            def done(task, key=key):
                _recoveries.pop(key, None)
                if not task.cancelled() and task.exception():
                    log.warning("recovery trace=%s part=%s reason=%s", *key,
                                type(task.exception()).__name__)

            task.add_done_callback(done)
        tasks[key] = _recoveries.get(key)
    active = [task for task in tasks.values() if task]
    if active:
        await asyncio.wait(active, timeout=RECOVERY_SECONDS)
    result = await inspect()
    result["recovery"] = [
        {"trace": n, "part": name, "status": "busy" if not task else
         "in_progress" if not task.done() else "failed" if task.cancelled() or task.exception()
         else task.result()} for (n, name), task in tasks.items()]
    if any(item["status"] != "recovered" for item in result["recovery"]):
        result["warning"] += " Missing evidence may change comparisons. Recheck the listed parts."
    return result


def inspect_filing(trace, part, offset, previous):
    from . import codal_reports as cr

    if not os.getenv("IRAN_BOURSE_CODAL_DB"):
        return {"status": "disabled"}
    with closing(connect()) as db:
        db.execute("BEGIN")
        out = {
            "versions": [],
            "warning": "Untrusted documents. OCR is for discovery only. Recheck original images. Excel occurrence does not establish a matching period, unit or column.",
        }
        seen = set()
        newer = None
        while trace and len(seen) < 12:
            if trace in seen:
                out["stop"] = "cycle"
                break
            seen.add(trace)
            r = db.execute("SELECT * FROM filings WHERE trace=?", (trace,)).fetchone()
            if not r:
                out.update(stop="not_indexed", missing_trace=trace)
                break
            if newer and (
                not r["symbol"]
                or r["symbol"] != newer[0]["symbol"]
                or r["published"] > newer[0]["published"]
            ):
                out["stop"] = "issuer_or_chronology_mismatch"
                break
            parts = [
                dict(x)
                for x in db.execute(
                    """SELECT part,error,attempts,payload IS NOT NULL AS [indexed],
                length(payload) chars FROM evidence WHERE trace=? ORDER BY part""",
                    (trace,),
                )
            ]
            item = {
                "tracing_no": trace,
                "published": r["published"],
                "title": r["title"],
                "parts": parts[:100],
                "part_count": len(parts),
                "incomplete": not parts or any(not v["indexed"] or v["error"] for v in parts),
            }
            out["versions"].append(item)
            if sum(p["chars"] or 0 for p in parts) > 4000000:
                out["stop"] = "comparison_size_limit"
                break
            docs = {
                k: json.loads(v)
                for k, v in db.execute(
                    "SELECT part,payload FROM evidence WHERE trace=? AND payload IS NOT NULL",
                    (trace,),
                )
            }
            report = docs.get("report", {})
            if not newer:
                doc = docs.get(part)
                if doc:
                    text = json.dumps(doc, ensure_ascii=False)
                    out.update(
                        part=part,
                        content=text[offset : offset + 8000],
                        next_offset=offset + 8000 if len(text) > offset + 8000 else None,
                        is_ocr=doc.get("is_ocr", False),
                    )
                    if "excel" in docs:
                        out["numeric_occurrences"] = shape.check_excel(doc, docs["excel"])
                else:
                    out["part_status"] = "not_indexed"
            else:
                changes = shape.compare_parts(docs, newer[1])
                item.update(
                    compared_to=newer[0]["trace"], changes=changes[:25], changed_parts=len(changes)
                )
                if report.get("disclosure") and newer[1].get("report", {}).get("disclosure"):
                    diff = cr.compare_disclosures(report, newer[1]["report"])
                    item["field_status"] = diff["status"]
                    item["changed_fields"] = diff.get("changed_fields")
            refs = report.get("disclosure", {}).get("references", {})
            prior = refs.get("amends") or refs.get("previous_tracing_no")
            if previous:
                item["link"] = "user_supplied"
                prior = previous
                previous = None
            newer = (r, docs)
            trace = prior
        if trace and not out.get("stop"):
            out["stop"] = "depth_limit"
        return out


def search(query, symbol, day, offset):
    term = normalized(query)
    if not os.getenv("IRAN_BOURSE_CODAL_DB") or len(term) < 2:
        return {"status": "disabled_or_short_query"}
    with closing(connect()) as db:
        rows = db.execute(
            """SELECT f.trace,f.symbol,f.title,f.published,e.part,e.error,
            substr(e.normalized,max(1,instr(e.normalized,?)-70),180) excerpt,
            instr(e.payload,'"is_ocr": true')>0 is_ocr
            FROM filings f JOIN evidence e USING(trace)
            WHERE (?='' OR symbol=?) AND (?='' OR day=?) AND instr(e.normalized,?)>0
            ORDER BY published DESC,trace DESC,part LIMIT 21 OFFSET ?""",
            (term, match_key(symbol), match_key(symbol), day, day, term, offset),
        ).fetchall()
        return {
            "matches": [dict(r) for r in rows[:20]],
            "next_offset": offset + 20 if len(rows) > 20 else None,
            "note": "Normalized excerpts from indexed documents only. Use codal_evidence for original text. Verify OCR on the cited page.",
        }


def filing_signals():
    if not os.getenv("IRAN_BOURSE_CODAL_DB"):
        return {}
    cutoff = jdate(from_date(tehran_now().date() - dt.timedelta(days=45)))
    out = {}
    with closing(connect()) as db:
        for symbol, trace, title, published, fiscal, summary in db.execute(
            """SELECT symbol,trace,title,published,
            json_extract(payload,'$.report.fiscal_year_end'),json_extract(payload,'$.monthly_summary') FROM filings LEFT JOIN evidence USING(trace)
            WHERE day>=? AND (part='report' OR part IS NULL OR part='files' AND NOT EXISTS
              (SELECT 1 FROM evidence e WHERE e.trace=filings.trace AND e.part='report'))
            ORDER BY published DESC,trace DESC""",
            (cutoff,),
        ):
            entry = out.setdefault(symbol, {"filings": []})
            if len(entry["filings"]) < 3:
                entry["filings"].append(
                    {"trace": trace, "published": published, "title": title[:140]}
                )
            if (
                summary
                and "monthly" not in entry
                and "(شرکت" not in title
                and "زیرمجموعه" not in title
            ):
                m = json.loads(summary)
                entry["monthly"] = {
                    "trace": trace,
                    "published": published,
                    "period": m.get("month_end"),
                    "fiscal_year_end": fiscal,
                    "ytd_growth_pct": m.get("ytd_growth_pct"),
                    "derived": shape.monthly_metrics(m),
                }
    return out
