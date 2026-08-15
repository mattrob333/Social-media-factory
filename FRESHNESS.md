# Freshness window: 48 hours

The Social Media Factory is a **same-week news desk**, not a backlog.

**Publishing window is 48 hours.** If a source item or factory idea is older
than that, it is dead inventory. It gets deleted. It does not sit in
`queue/` waiting for a later week.

## The rule

- **Cutoff = now minus 48 hours** (UTC).
- Anything older than the cutoff is dropped, not queued.
- A file with **no date** is treated as stale and deleted.
- Folder `README.md` files stay. The empty queue folders stay.

On 2026-08-15 that cutoff is 2026-08-13. Matt tightened the earlier
"older than one week" Managing Editor note to this 48-hour window.

## What the factory does with old ideas

| Kind of file | Older than 48h? | What happens |
|--------------|-----------------|--------------|
| Queue idea (`queue/inbox`, `scored`, `timely`, `drafts`, `graded`, `approved`, `network`, `newsletter`) | Yes, or no date | **Deleted** |
| Queue `README.md` | n/a | **Kept** |
| `history/processed.yaml` IDs from May/June/July | Yes | **Cleared** so the miner does not treat them as live |
| Fresh ingest excerpts | Yes | Never written; age filter drops them first |

There is no "we'll get to it later" pile. Stale ideas read as stale posts.

## How ingest enforces it

`./ingest-tick.sh` is the 48-hour ingest.

- Reads only the existing configs: `channels.yaml`, `x-accounts.yaml`,
  `bookmarks.yaml`, `github-trending.yaml`. It does not invent watchlist
  handles.
- Drops every source item older than `now - 48h`.
- Writes **quote-length excerpts + links only** under
  `ingest/fresh/YYYY-MM-DD/`. It never copies a full post or transcript.
- Does not invent Matt facts, numbers, customers, or takes. It does not
  draft posts.
- Prints `kept` vs `dropped-for-age` (and `dropped-no-date`).
- On a live run it also purges stale files from `queue/`.

```bash
./ingest-tick.sh --help      # explains the cutoff
./ingest-tick.sh --dry-run   # fetch + filter, write nothing
./ingest-tick.sh             # purge stale queue + write today's fresh folder
```

X posts and X bookmarks are only fetched when API credentials are present
in the environment. If they are missing, those sources are skipped — not
faked.
