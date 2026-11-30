How TimescaleDB symptoms map to labels:
- data/stale: the database is up, but data stopped arriving or stopped being refreshed: dashboards or queries show the newest rows (or continuous aggregates) hours old.
- database/failure: the database is down or refuses connections; writers and readers fail outright.
- Slow queries on a healthy database are database/latency; full disks or pools are database/saturation.
