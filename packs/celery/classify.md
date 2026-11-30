How Celery symptoms map to labels:
- batch/failure: tasks run and fail: "Task ... raised unexpected", or a worker process is killed mid-task (WorkerLostError, often the kernel's OOM killer).
- queue/not_consumed: tasks wait and nothing picks them up: the workers can't reach the broker, or none are running.
- batch/schedule: periodic tasks (beat) don't fire on schedule.
- runtime/down or runtime/stalled: the worker container itself is down or silent.
