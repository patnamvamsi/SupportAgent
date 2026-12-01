# Container control (ADR-0027 §4)

SupportAgent never gets the Docker socket. This stack runs a deny-by-default
proxy in front of it (`haproxy`, see `haproxy.cfg`). It allows only these calls,
and only with SupportAgent's user and token:

- `GET /containers/<name>/json`: a dry run reads the container's state;
- `POST /containers/<name>/restart|stop|start`: an approved step runs.

Both apply only to the containers named in `SA_CONTROL_CONTAINERS`, plus the
canary that the binding probes restart. Everything else gets a 403: exec,
create, delete, images, volumes, networks, and every other container.

```sh
export SA_CONTROL_TOKEN=$(openssl rand -hex 24)
export SA_CONTROL_CONTAINERS='proj-feed-1|proj-consumer-1'   # exact names; write "." as "\."
docker compose -p sa-control -f docker/control/compose.yaml up -d
docker network connect <supportagent's network> sa-control-sa-control-1
supportagent control bind          # http://supportagent:<token>@sa-control-sa-control-1:2375
```

`control bind` stores the credential only if it can read and restart the canary
and is refused restarting an unlisted container, exec, listing images, and
creating or deleting a container. The worker runs the probes again every day and
unbinds a credential that can do more. Each catalog service a runbook acts on
names its container (`container:` in the catalog).
