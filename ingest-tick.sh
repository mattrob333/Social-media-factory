#!/usr/bin/env bash
# Social Media Factory — 48-hour freshness ingest
#
# CUTOFF RULE
#   cutoff = now (UTC) minus 48 hours
#   Source items older than that cutoff are dropped-for-age.
#   Items with no date are treated as stale and dropped.
#   Queue idea files follow the same window: older than 48h is deleted,
#   not kept as a backlog. Folder README.md files are never deleted.
#
# This replaces the July 23, 2026 stub that only echoed Windows paths.
# It reads the existing YAML configs. It does not add watchlist handles
# and it does not invent posts or Matt facts.
#
# Usage:
#   ./ingest-tick.sh --help
#   ./ingest-tick.sh --dry-run
#   ./ingest-tick.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$ROOT/scripts/ingest_fresh.py" "$@"
