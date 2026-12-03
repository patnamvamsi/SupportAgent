"""WP-306: the Helm chart renders one migrated, single-replica instance per system.

Canonical test ID from 13-wp §WP-306: ``test_helm_template_renders``. It needs
``helm`` on the PATH: GitHub's Ubuntu runners have it, so CI renders the chart;
a machine without it skips the rendering tests.
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 — runs helm, a fixed binary, on the repo's own chart
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "supportagent"


def _helm() -> str:
    found = shutil.which("helm")
    if found is None:
        pytest.skip("helm isn't installed here (CI's runners have it)")
    return found


def _render(*sets: str) -> list[dict[str, Any]]:
    args = [arg for s in ("existingSecret=sa-env", *sets) for arg in ("--set", s)]
    helm = _helm()
    lint = subprocess.run(  # noqa: S603 — fixed binary and arguments
        [helm, "lint", str(CHART), *args], capture_output=True, text=True, check=False
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    out = subprocess.run(  # noqa: S603
        [helm, "template", "sa", str(CHART), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def _one(docs: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    (found,) = [d for d in docs if d["kind"] == kind]
    return found


def test_chart_tracks_the_release() -> None:
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert chart["appVersion"] == version, "Chart.yaml appVersion follows pyproject's version"
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["database"]["mode"] == "postgres" and values["existingSecret"] == ""
    litestream = values["database"]["sqlite"]["litestream"]["image"]
    assert litestream.endswith(":0.3.13"), "the Litestream CI tests (WP-208)"


def test_helm_template_renders() -> None:
    docs = _render()
    deploy = _one(docs, "Deployment")
    spec = deploy["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}, "ADR-0015"
    pod = spec["template"]["spec"]
    assert [c["name"] for c in pod["initContainers"]] == ["migrate"], "migrate before it starts"
    assert pod["initContainers"][0]["args"] == ["migrate", "--config", "supportagent.yaml"]
    (app,) = pod["containers"]
    assert app["image"] == "ghcr.io/patnamvamsi/supportagent:0.2.0"
    assert app["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert app["envFrom"] == [{"secretRef": {"name": "sa-env"}}]
    assert pod["securityContext"]["runAsUser"] == 10001
    assert app["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["mountPath"] for m in app["volumeMounts"]}
    assert {"/app/supportagent.yaml", "/app/catalog", "/app/local", "/tmp"} <= mounts  # noqa: S108
    pvc = _one(docs, "PersistentVolumeClaim")
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep", "the vault"
    assert not [d for d in docs if d["kind"] in {"Ingress", "ServiceAccount"}]
    assert pod["serviceAccountName"] == "default"

    sqlite = _render(
        "database.mode=sqlite",
        "database.sqlite.litestream.existingSecret=ls-env",
        "ingress.enabled=true",
        "ingress.tlsSecret=sa-tls",
        "image.digest=sha256:" + "a" * 64,
        "serviceAccount.create=true",
        "serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn=arn:aws:iam::1:role/sa",
    )
    pod = _one(sqlite, "Deployment")["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["initContainers"]] == ["restore", "migrate"]
    assert [c["name"] for c in pod["containers"]] == ["app", "litestream"]
    app = pod["containers"][0]
    assert app["image"].endswith("@sha256:" + "a" * 64), "a digest pins the image"
    assert {"name": "SUPPORTAGENT_DB_URL", "value": "sqlite:////app/local/supportagent.db"} in (
        app["env"]
    )
    account = _one(sqlite, "ServiceAccount")
    assert account["metadata"]["annotations"] == {
        "eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/sa"
    }
    assert pod["serviceAccountName"] == account["metadata"]["name"], "IRSA for KMS (ADR-0030)"
    ingress = _one(sqlite, "Ingress")
    assert ingress["spec"]["tls"][0]["secretName"] == "sa-tls"


def test_helm_refuses_a_release_without_its_secret() -> None:
    helm = _helm()
    out = subprocess.run(  # noqa: S603
        [helm, "template", "sa", str(CHART)], capture_output=True, text=True, check=False
    )
    assert out.returncode != 0 and "existingSecret" in out.stderr
