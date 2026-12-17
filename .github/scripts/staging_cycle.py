#!/usr/bin/env python3
"""Run the reviewed OPS-02 control cycle on exactly one STG application."""
import base64
from dataclasses import dataclass
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


PACKAGE = "sergeiivanovmore-ai/jt-design-site-staging"
IMAGE = "ghcr.io/" + PACKAGE
APP = "xaxmfriz1eaiomsdxg9twfoc"
APP_NAME = "jt-design-staging"
STG = "https://stg.jt-design.ru"
API = "http://127.0.0.1:18000/api/v1"
ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
MAX_BODY = 2 * 1024 * 1024
TERMINAL_FAILURE = {"failed", "error", "cancelled", "canceled"}
TERMINAL_SUCCESS = {"finished", "success", "succeeded"}


@dataclass(frozen=True)
class Version:
    reference: str
    manifest: str
    config: str
    marker: str | None


PREVIOUS = Version(
    "sha256:ac4bdcfe030b5ac9923bfb600a0a353171bc69f129d329e60ff10d76d8904fa3",
    "sha256:66f26378719e9c32b251866d7304bd0e6f691bdc88b3ba7a3d5261799f94d5ba",
    "sha256:de26673feef06e61ae7518b3c7b256aabe414bf91dd0dd6cfd76889f54d9b424",
    None,
)
CANDIDATE = Version(
    "sha256:277597852f1cce6b13e1cc56696773fd588b334006d75ee30627aa5fe05f553e",
    "sha256:277597852f1cce6b13e1cc56696773fd588b334006d75ee30627aa5fe05f553e",
    "sha256:1f363d3f8bc2c3d19f20db11d043e2bfbb7fef8c9543443a6c6f282e2b7e78bd",
    "ops-02",
)


class CycleError(RuntimeError):
    pass


class UnknownDeployment(CycleError):
    """Coolify may still be deploying; issuing another POST is unsafe."""


class RouteExposed(CycleError):
    """Public access changed; the ingress incident needs independent isolation."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


def http(url, headers=None, method="GET"):
    try:
        response = HTTP.open(Request(url, headers=headers or {}, method=method), timeout=12)
    except HTTPError as error:
        response = error
    except (OSError, URLError):
        raise CycleError("HTTP transport failed") from None
    with response:
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise CycleError("HTTP response exceeded limit")
        return response.status, response.headers, body


def checked_json(status, body, label):
    if status != 200:
        raise CycleError(f"{label} returned HTTP {status}")
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        raise CycleError(f"{label} returned invalid JSON") from None
    if not isinstance(value, dict):
        raise CycleError(f"{label} did not return an object")
    return value


class Operations:
    def __init__(self, proof_command):
        self.proof_command = proof_command
        self.viewer = basic(os.environ["STG_VIEWER"], os.environ["STG_VIEWER_PASSWORD"])
        self.deploy_auth = "Bearer " + os.environ["STG_DEPLOY_TOKEN"]
        self.registry_auth = basic(os.environ["REGISTRY_USER"], os.environ["REGISTRY_PASSWORD"])

    @staticmethod
    def command_env(*names):
        return {key: os.environ[key] for key in ("PATH", "HOME", *names) if key in os.environ}

    def manifest(self, ref):
        query = urlencode({"service": "ghcr.io", "scope": f"repository:{PACKAGE}:pull"})
        status, _, body = http("https://ghcr.io/token?" + query,
                               {"Authorization": self.registry_auth})
        token = checked_json(status, body, "GHCR token")["token"]
        status, _, body = http(f"https://ghcr.io/v2/{PACKAGE}/manifests/{ref}",
                               {"Authorization": "Bearer " + token, "Accept": ACCEPT})
        return digest(body), checked_json(status, body, "GHCR manifest")

    def verify_registry_version(self, version):
        actual, manifest = self.manifest(version.reference)
        if actual != version.reference:
            raise CycleError("Registry returned a different reference digest")
        if version.reference != version.manifest:
            entries = [item["digest"] for item in manifest.get("manifests", [])
                       if item.get("platform", {}).get("os") == "linux"
                       and item.get("platform", {}).get("architecture") == "amd64"]
            if entries != [version.manifest]:
                raise CycleError("Registry index has an unexpected linux/amd64 manifest")
            actual, manifest = self.manifest(version.manifest)
        if actual != version.manifest or manifest.get("config", {}).get("digest") != version.config:
            raise CycleError("Registry manifest or config digest differs from the approved version")

    def tag(self):
        return self.manifest("staging")[0]

    def expect_tag(self, version):
        if self.tag() != version.reference:
            raise CycleError("STG tag does not match the approved expected state")

    def promote(self, current, target):
        self.expect_tag(current)
        try:
            subprocess.run(
                ["docker", "buildx", "imagetools", "create", "--prefer-index=false",
                 "--tag", IMAGE + ":staging", IMAGE + "@" + target.reference],
                env=self.command_env("DOCKER_CONFIG"),
                check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, OSError):
            # A registry write can have succeeded even if its client failed.
            self.expect_tag(target)
        self.expect_tag(target)

    def api(self, path, method="GET"):
        status, _, body = http(API + path, {"Authorization": self.deploy_auth}, method)
        return checked_json(status, body, "Coolify")

    def check_application(self):
        app = self.api(f"/applications/{APP}")
        if (app.get("uuid"), app.get("name"), app.get("fqdn"),
            app.get("docker_registry_image_name"), app.get("docker_registry_image_tag")) != (
                APP, APP_NAME, STG, IMAGE, "staging"):
            raise CycleError("Coolify metadata does not match the fixed STG target")
        if app.get("ports_mappings") or not app.get("is_http_basic_auth_enabled"):
            raise CycleError("STG ingress state differs from the approved configuration")
        settings = app.get("settings") or {}
        for name in ("is_auto_deploy_enabled", "is_preview_deployments_enabled"):
            if app.get(name, settings.get(name)) is not False:
                raise CycleError("STG auto-deploy or previews are enabled or unverified")
        if app.get("noindex_domains") != [STG]:
            raise CycleError("STG noindex configuration differs from the approved target")

    def check_idle(self):
        recent = self.api(f"/deployments/applications/{APP}?take=10").get("deployments")
        if not isinstance(recent, list) or not recent:
            raise CycleError("STG deployment history is unavailable")
        if any(item.get("status", "").lower() not in TERMINAL_SUCCESS | TERMINAL_FAILURE for item in recent):
            raise CycleError("STG has an active or unrecognized deployment")

    def deploy(self, target):
        try:
            self.check_application()
            self.check_idle()
            self.expect_tag(target)
        except CycleError as error:
            raise UnknownDeployment(f"Deploy preflight stopped: {error}") from None
        try:
            queued = self.api("/deploy?" + urlencode({"uuid": APP}), "POST")["deployments"]
            item, = queued
            deployment = item["deployment_uuid"]
            if item.get("resource_uuid") != APP or not re.fullmatch(r"[a-z0-9]{12,64}", deployment):
                raise ValueError
        except (CycleError, ValueError, KeyError, TypeError):
            raise UnknownDeployment("Deploy outcome unknown; reconcile Coolify history before another write") from None
        print(f"Coolify STG deployment: {deployment}", flush=True)

        deadline = time.monotonic() + 480
        while time.monotonic() < deadline:
            try:
                result = self.api(f"/deployments/{deployment}")
                app = result["application"]
                if result.get("deployment_uuid") != deployment or (app.get("uuid"), app.get("name")) != (APP, APP_NAME):
                    raise ValueError
                status = result["status"].lower()
            except (CycleError, ValueError, KeyError, TypeError, AttributeError):
                time.sleep(4)
                continue
            if status in TERMINAL_SUCCESS:
                self.expect_tag(target)
                return
            if status in TERMINAL_FAILURE:
                raise CycleError("Coolify confirmed a terminal STG deployment failure")
            time.sleep(4)
        raise UnknownDeployment("Deploy is not confirmed terminal; no second deploy was attempted")

    def runtime(self, version):
        try:
            result = subprocess.run(self.proof_command, check=True, timeout=45,
                                    env=self.command_env(), capture_output=True)
            proof = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise CycleError("Independent RU staging-proof failed") from None
        if not re.fullmatch(APP + r"-[0-9]{8}T[0-9]{6}", proof.get("container", "")):
            raise CycleError("Independent proof returned an unexpected STG container")
        if (proof.get("status"), proof.get("health"), proof.get("http_health_status"),
            proof.get("http_index_status")) != ("running", "healthy", 200, 200):
            raise CycleError("Independent proof reported unhealthy STG")
        if (IMAGE + "@" + version.reference not in (proof.get("repo_digests") or [])
            or proof.get("image_id") not in {version.reference, version.manifest, version.config}):
            raise CycleError("Independent runtime digest does not match the approved version")
        print(f"Verified STG runtime: {version.reference}", flush=True)

    def smoke(self, version):
        for path in ("/", "/health"):
            url = STG + path
            for auth in (None, basic("ops02-invalid", "invalid-probe-value")):
                headers = {"Authorization": auth} if auth else {}
                code, response, _ = http(url, headers)
                if code == 200:
                    raise RouteExposed("STG served unauthenticated content; isolate ingress before any new deploy")
                if code != 401 or not response.get("WWW-Authenticate", "").lower().startswith("basic "):
                    raise CycleError("STG did not return the expected Basic Auth challenge")
            code, response, body = http(url, {"Authorization": self.viewer})
            robots = {word.strip() for word in response.get("X-Robots-Tag", "").lower().split(",")}
            cache = {word.strip() for word in response.get("Cache-Control", "").lower().split(",")}
            if code != 200 or not {"noindex", "nofollow"} <= robots or "no-store" not in cache:
                raise CycleError("Authenticated STG response failed security or HTTP checks")
            if path == "/health":
                if body.strip() != b"ok" or response.get("X-JT-Staging-Probe") != version.marker:
                    raise CycleError("STG health response does not match the approved version")
            elif not body:
                raise CycleError("STG index is empty")

    def prod_snapshot(self):
        css = []
        for host in ("jt-design.ru", "www.jt-design.ru"):
            for path, expected in (("/", 200), ("/health", 200), ("/VPN", 404),
                                   ("/scope/test", 404), ("/css/carousel.css", 200)):
                status, _, body = http(f"https://{host}{path}")
                if status != expected:
                    raise CycleError("External PROD read-only check failed")
                if path == "/css/carousel.css":
                    css.append(digest(body))
        return tuple(css)


def verify_live(ops, version, baseline):
    ops.expect_tag(version)
    ops.runtime(version)
    try:
        ops.smoke(version)
    except RouteExposed:
        raise
    except CycleError:
        time.sleep(5)
        ops.smoke(version)
    if ops.prod_snapshot() != baseline:
        raise CycleError("External PROD baseline changed during the STG cycle")


def run_cycle(ops):
    ops.check_application()
    ops.check_idle()
    ops.verify_registry_version(PREVIOUS)
    ops.verify_registry_version(CANDIDATE)
    baseline = ops.prod_snapshot()
    verify_live(ops, PREVIOUS, baseline)

    # A failed or uncertain registry write stays outside the rollback block.
    ops.promote(PREVIOUS, CANDIDATE)
    release_error = None
    try:
        ops.deploy(CANDIDATE)
        verify_live(ops, CANDIDATE, baseline)
    except (UnknownDeployment, RouteExposed):
        raise
    except CycleError as error:
        release_error = error
        print(f"Candidate failed: {error}. Attempting the approved return.", flush=True)

    ops.check_application()
    ops.check_idle()
    ops.promote(CANDIDATE, PREVIOUS)
    ops.deploy(PREVIOUS)
    verify_live(ops, PREVIOUS, baseline)
    print("Original digest and protected STG restored; external PROD baseline matched.", flush=True)
    if release_error:
        raise CycleError("Candidate failed; return to the original digest was verified")


def main():
    if len(sys.argv) < 2:
        print("Missing fixed staging-proof command", file=sys.stderr)
        return 2
    try:
        for name in ("STG_VIEWER", "STG_VIEWER_PASSWORD", "STG_DEPLOY_TOKEN",
                     "REGISTRY_USER", "REGISTRY_PASSWORD"):
            if not os.environ.get(name):
                raise CycleError(f"Missing environment binding: {name}")
        run_cycle(Operations(sys.argv[1:]))
        return 0
    except (CycleError, OSError, ValueError, KeyError, TypeError) as error:
        # Never print arbitrary response bodies, headers, commands or secrets.
        message = str(error) if isinstance(error, CycleError) else type(error).__name__
        print(f"OPS-02 stopped: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
