How Redis symptoms map to labels:
- database/failure: Redis is down or refuses connections; clients log ConnectionError or "Connection refused", and work that needs it (cache reads, task queues, locks) fails outright.
- database/saturation: Redis is up but full or overloaded: "OOM command not allowed" on writes, keys evicted under maxmemory, or "max number of clients reached".
- A slow app whose Redis is healthy is not a database label.
