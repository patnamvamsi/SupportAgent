---
title: Writer down
owner: readings-team
version: "1"
last_updated: 2026-12-02
services: [writer]
hypotheses: [compose_container_down]
sop:
  when: [compose_container_down]
  steps:
    - id: start
      kind: service_start
      note: Start the writer. It resumes from its cursor in ingest_cursor, so nothing is lost or written twice.
      target: writer
      verify: "check:compose_container_down"
---
# Writer down

The writer consumes `readings.raw` and keeps its place in `ingest_cursor`, so starting
it again is safe: it picks up where it stopped.

1. Start the writer's container (proposed with its dry run).
2. Verified when the container runs and the container-down check no longer holds.
