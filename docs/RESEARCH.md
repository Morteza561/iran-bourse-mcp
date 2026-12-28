# Research extension

Use market_watch(detail="census", limit=700) separately for bourse stocks, fara stocks and base. Record all pages and check truncated. Normal mode requires TSETMC NO and excludes NS per the screening policy. Check conflicts against trading_status. This feed cannot certify inactive listings.

real_legal_flow accepts a list of up to five symbols plus sessions, an array of up to 21 consecutive exchange dates YYYY-MM-DD newest first. The caller supplies the calendar. Calculate daily values from published TSETMC history. Missing sessions interrupt rolling windows. Use 21 dates for today's buyer per-capita divided by the median of 20 earlier observations. The Portainer volume stores validated requested records. Refresh on demand after one hour for recent dates and seven days for older dates. No scheduled upstream sweep.

financial_statements chooses the requested sheet scope inside a filing. Use report.consolidated and the returned sheet ids. quality_checks are individual checks, insufficient for a full Piotroski score.

## Offline replay

Run python -m iran_bourse_mcp.research snapshot.json output.csv with a smart-money v1 JSON snapshot. Optional --archive accepts JSON lines of [universe_id, ins_code_string, TSETMC_clientType_rows]. Optional --weights accepts a JSON map of seven component weights totaling 100. Use --forward with a common future holding period CSV containing id,entry_date,exit_date,adjusted_open,adjusted_close for gross forward returns. Missing exits stay blank. Use point-in-time universes, keep delistings and check investability separately.

The estimated research variant reuses original volume and intraday scores. Persistence awards 20 per positive day in five. Per-capita is 50 times the median ratio capped at 100. Published flow uses 50 plus net turnover percentage clipped to 0–100. Buyer power p maps to 100p/(1+p) when available. Relative strength uses 50 plus five times the five-session excess percentage points clipped to 0–100. Supplied index membership is unverified. Missing benchmarks use the median of at least three other same-market industry peers. Single-price sessions use a separate net turnover proxy capped at 50 points. This duplicates some flow exposure and requires validation. Missing scores remain ranges. Review flags are exploratory and do not assess fundamentals, execution or investment suitability.
