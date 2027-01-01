# Research extension

## Codal traffic

Check `research_health.codal_traffic` for per-host HTTP counts, interactive and background requests, cooldowns and the current gap. Counters reset on process restart. The last 50 outcomes measure response acceptance. Verify extracted tables separately. Redirect hops count as requests.

Search and file reads share one queue per client. Waiting interactive work goes first after the current operation finishes. A 429 stops retries and pauses that host for at least 60 seconds or longer if requested by Retry-After. CAPTCHA detection pauses access for five minutes. No challenge response is submitted. Backoff can reach eight times the configured gap and halves after 20 consecutive successes.

The collector retries previously failed report PDFs and Excel exports once under the revised reader. It accepts a known ASP.NET error trailer only after checking PDF end markers and the cross-reference offset. For Office HTML exports, table names and cell addresses refer to the exported tables in document order.

Use market_watch(detail="census", limit=700) separately for bourse stocks, fara stocks and base. Record all pages and check truncated. Normal mode requires TSETMC NO and excludes NS per the screening policy. Check conflicts against trading_status. This feed cannot certify inactive listings.

real_legal_flow accepts a list of up to five symbols plus sessions, an array of up to 21 consecutive exchange dates YYYY-MM-DD newest first. The caller supplies the calendar. Calculate daily values from published TSETMC history. Missing sessions interrupt rolling windows. Use 21 dates for today's buyer per-capita divided by the median of 20 earlier observations. The Portainer volume stores validated requested records. Refresh on demand after one hour for recent dates and seven days for older dates. No scheduled upstream sweep.

financial_statements chooses the requested sheet scope inside a filing. Use report.consolidated and the returned sheet ids. quality_checks are individual checks, insufficient for a full Piotroski score.

## Offline replay

Run python -m iran_bourse_mcp.research snapshot.json output.csv with a smart-money v1 JSON snapshot. Optional --archive accepts JSON lines of [universe_id, ins_code_string, TSETMC_clientType_rows]. Optional --weights accepts a JSON map of seven component weights totaling 100. Use --forward with a common future holding period CSV containing id,entry_date,exit_date,adjusted_open,adjusted_close for gross forward returns. Missing exits stay blank. Use point-in-time universes, keep delistings and check investability separately.

The estimated research variant reuses original volume and intraday scores. Persistence awards 20 per positive day in five. Per-capita is 50 times the median ratio capped at 100. Published flow uses 50 plus net turnover percentage clipped to 0–100. Buyer power p maps to 100p/(1+p) when available. Relative strength uses 50 plus five times the five-session excess percentage points clipped to 0–100. Supplied index membership is unverified. Missing benchmarks use the median of at least three other same-market industry peers. Single-price sessions use a separate net turnover proxy capped at 50 points. This duplicates some flow exposure and requires validation. Missing scores remain ranges. Review flags are exploratory and do not assess fundamentals, execution or investment suitability.

## Historical data

Compose imports a checksum-pinned [Tehran Stocks snapshot](https://github.com/ghodsizadeh/tehran-stocks/releases/tag/data-latest) in the background on first start. Allow 2 GiB free and install zstd for a manual setup. Set IRAN_BOURSE_SNAPSHOT to the SQLite path and IRAN_BOURSE_SEED_SNAPSHOT=1 to enable download. A changed upstream artifact fails closed. Live queries stay available independently.

Use price_history(symbol="فولاد", archive=true, limit=3) for stored prices. The December 16, 2026 snapshot covers prices through December 15 and investor flows through November 25 at most. Compose sets IRAN_BOURSE_SYNC=1. A single background writer resumes at startup and schedules completed sessions at 19:00 Tehran time. It uses TSETMC directly, prioritizes active instruments by turnover and rotates through older symbols. It requests up to 40 instruments per batch with a two-second gap between calls. It revisits seven calendar days for corrections, retries gaps twice and pauses after throttling. Prices and reconciled flows commit together per instrument. This updates raw history only. Check each symbol's coverage. Adjustments can include events through the snapshot date. Avoid using these adjustments as point-in-time data.

Use real_legal_flow(symbol=["فولاد","وبملت"], sessions=["2026-11-25","2026-11-24"], archive=true) for offline investor flows. Inspect missing and rejected dates before comparing windows. A mismatch in published trade totals can reflect different coverage. Excluding these rows avoids assuming they are comparable.

## Codal review

Use codal_letter(tracing_no=[1663231,1662583,1662728]) for up to five summaries. Check status and retry. Open individual filings for full text and tables. For a supporting document list, use codal_attachment(tracing_no=1663231), then add index=1 and page=1. Docker includes Poppler and Ketab v10 with PP-OCRv6 for text detection only. OCR runs locally when the PDF text looks unusable. Check text_method and is_ocr. Treat OCR as a search aid and re-read the original page for any material claim. Verify every figure against the returned image. Set extract_text=false to skip extraction.

IRAN_BOURSE_CODAL_DB enables shared on-disk caching of public Codal records and documents. Listing rows expire after seven days, reports and attachment lists after six hours and PDFs after thirty days. Recheck amendments separately. Cached documents can lag source changes. The compressed payload budget is 512 MiB. SQLite indexes and free pages may consume additional space.

## Incremental and comparative research

- Pass the last seen tracing number to `codal_filings(since_tracing_no=..., limit=100)`. Keep filters fixed and follow `checkpoint.next_page`. Deduplicate by tracing number because the upstream pages may move. A missing checkpoint leaves the interval unverified.
- For a saved HTTPS Decision.aspx link, pass `page_url` and the matching tracking number to `codal_letter`. This skips listing search. An auditor cover without embedded identity may require a known statement sheet or a normal listing lookup. Attachment lists require the normal lookup.
- Use `compare_previous=true` on a material disclosure. The result covers one linked predecessor. Compare the issuer's reason and attachments separately. A reference can point to a different form. Equal field values alone do not rule out a correction.
- For PDF discovery use `codal_attachment(tracing_no=1662728,index=1,search_text="درآمد")`. Check the image on a match. Continue with `search.next_page`. A call checks at most three pages and can stop earlier. OCR and truncated text can miss content.
- Statement sources use one-based rows of the parsed table. Part 2 denotes the second half of a side-by-side table. Check the original column label, scope and unit. Balance differences are in the statement's reported unit. Missing inputs omit the corresponding check. Annual replacements have their own source in `last_year_from`.

## History and evaluation

For larger screens use `real_legal_flow(archive=true,compact=true,...)` with up to 100 insCodes and 21 dated sessions. Check missing dates, rejected rows and coverage before comparing scores. Untracked rows predate the checks or await refresh. Last-check timestamps in UTC describe ingestion, not original publication. SQLite records changed values in archive_revisions and observed alternate names in symbol_observations. These start at upgrade and cannot reconstruct every historical listing.

The offline replay accepts --buy-bps and --sell-bps for assumed costs on each side. The forward CSV can include entry_tradable and exit_tradable as 1 or 0. Only confirmed tradable rows with both prices enter estimated net means. Other rows retain an explicit status. The equal-weight baseline uses price and liquidity eligible rows and includes any eligible flagged rows. Compare excluded counts before interpreting results. The caller must supply verified adjustment factors, execution constraints and a snapshot available before entry.

## Operations

Portainer logs show per-tool elapsed milliseconds, rolling p50 and p95 over up to 200 calls per process, partial outcomes, HTTP request attempts including redirects, and Codal document hits by tier. The per-call hit percentage covers document reads only. Background history refreshes have separate batch logs.

## Daily collection and research

Compose sets IRAN_BOURSE_COLLECT=1. The first MCP session starts one background task on the service event loop. It shares document pacing, captcha cooldown and rendering locks with interactive reads. It starts with three Tehran calendar days and resumes stored listing pages and unfinished parts. Each page commits atomically. Discovery compares distinct tracing numbers against Codal's reported total. Listing failures pause collection for 15 minutes. Document failures have up to three attempts. Collection pauses below 1 GiB of free disk. The evidence tables share the Codal SQLite file but are independent of expiring cache entries. Monitor disk usage as the index grows.

- The collector shares ten document turns across four main reports, one financial sheet, one Excel workbook, one report PDF page, one attachment list, one attachment page and one oldest eligible job. If a preferred category is empty, the normal priority order fills the turn. Listing scans and idle ticks do not consume document turns. The rotation starts over on process restart. A turn can cost several requests or use cached data.
- research_health shows recent Jalali date coverage, errors, retries, history targets and process metrics. In documents, clean_last_hour counts parts with a payload, no warning or error, and a last attempt within the previous hour. For PDFs those counts are pages. In pdf_files, known counts distinct queued files per category, started counts files with page metadata and complete requires every page indexed without warnings and matching page totals. These counts describe the discovered queue. Further attachments can appear when their lists are read. Check financial figures against the original evidence.
- codal_archive_search searches normalized stored content. Use the returned trace and part in codal_evidence. Results are partial while indexing. Re-read all material OCR claims against original images.
- codal_evidence returns a paged JSON excerpt and up to twelve linked versions. Use previous for an explicit comparison when the issuer did not supply a machine-readable reference. Comparisons are positional for PDF images and Excel cells. Changed ordering or rendering may cause differences. Check the original period, scope and units. An Excel occurrence cannot verify a value by itself.
- daily_research uses bulk feeds, includes up to three indexed filing titles per symbol in 45 calendar days and estimates individual net flow using the day's average price. Inspect missing matches. No execution is implied.
- historical_universe joins dated prices and client data with watch rows captured from this release onward. The timestamp reflects observation. The exchange watch feed does not certify historical listing membership.

## Walk-forward evaluation

Use the existing research command with --walk-forward --forward prices.csv and repeat --additional-snapshot for later signal dates. Supply the original forward columns plus signal_date and, for each of entry and exit, suffixes _tradable, _halted, _limit_blocked and _value_rial. Pass 1 or 0 for each flag. Use --minimum-turnover in rial and --buy-bps and --sell-bps for assumed fees. Optional published_date must be on or before signal_date. Use ISO dates. Adjusted prices and dated execution evidence are caller supplied. Each period compares equal-weight observed returns with eligible peers and reports exclusions. Overlapping periods are not compounded.

## Archive reconciliation and document limits

Investor values for derivatives may be published per unit. The archive uses the exchange contract size only when both investor sides then match the published turnover in Rial and both volume totals match. Missing records stay unverified. The first upgrade requeues failed and incomplete instruments once.

The collector indexes up to 250,000 characters per page. Interactive reads retain the 12,000-character limit. The file limit is 16 MiB. A scan can be PNG or JPEG despite its listed extension. XLSX attachments expose cached cells in chunks of 250 through codal_attachment. An empty_excel_export has no table cells. Check the structured report sheets instead.

Financial statement listings for a specific issuer can remain cached for 120 seconds. Peer comparisons reuse the same validated pages as individual reports and omit cash flow for peers because the compared ratios use only income and balance sheet data.

## Coverage and recovery

With collection enabled, the initial scan schedules five years of publication dates, newest first. Existing days and older records survive restarts. Historical discovery yields to current listings and pauses at 3,000 active document jobs. A reserved oldest-job turn prevents starvation. One historical page per 20 busy cycles is the normal budget. Upstream cooldowns and disk limits still apply.

In research_health, monthly_coverage counts reconciled listing days separately from discovered and clean parts. New attachment formats are identified from the bytes. Older entries may show only an extraction method. The index size excludes external caches and WAL. Use queue and issues_by_reason to distinguish deferred work, partial documents and exhausted jobs. Measure a recent month before projecting a completion date.

codal_evidence can fetch a missing requested part or revision with one shared 30-second wait. Pending work continues in the current process. The collector resumes registered jobs after restart. Check recovery, incomplete and the original source before comparing. Uncached formulas and spreadsheet errors do not count as verified values. Transient statement HTTP 5xx failures get one bounded retry for selected statuses. No retry overrides 403, 429 or Retry-After.

The market archive checks for unmatched traded prices and investor records in the last 180 days per scheduled instrument, plus previously known gaps. This cannot identify sessions absent from both feeds.
