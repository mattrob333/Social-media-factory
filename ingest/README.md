# Fresh ingest output

`./ingest-tick.sh` writes quote-length excerpts + links here:

```
ingest/fresh/YYYY-MM-DD/
  index.md      ← kept vs dropped-for-age counts + short table
  items/        ← one short file per kept source item
```

This is **not** a post queue and **not** a backlog. Items older than 48
hours are never written (see `FRESHNESS.md`). Downstream loops may copy a
kept item into `queue/` only while it is still inside the window.
