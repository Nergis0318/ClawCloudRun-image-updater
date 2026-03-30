from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from typing import Annotated, Any, Sequence

import httpx
import typer
import urllib3
from kubernetes import client, config
from kubernetes.client import ApiException

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

DEFAULT_KINDS = ("deployment", "statefulset", "daemonset", "cronjob")

app = typer.Typer(
    add_completion=False,
    help="Check Kubernetes images for updates and optionally patch workloads.",
    no_args_is_help=True,
)


@dataclass(frozen=True)
class ImageReference:
    registry: str
    repository: str
    tag: str | None
    digest: str | None

    @property
    def registry_repository(self) -> str:
        return f"{self.registry}/{self.repository}"

    @property
    def tag_or_latest(self) -> str:
        return self.tag or "latest"

    @property
    def immutable(self) -> bool:
        return self.digest is not None and self.tag is None

    def with_digest(self, digest: str) -> str:
        base = self.registry_repository
        if self.tag is not None:
            return f"{base}:{self.tag}@{digest}"
        return f"{base}:{self.tag_or_latest}@{digest}"


@dataclass
class ContainerState:
    name: str
    image: str
    current_digest: str | None


@dataclass
class Workload:
    kind: str
    namespace: str
    name: str
    containers: list[ContainerState]
    init_containers: list[ContainerState]
    image_pull_secrets: list[str]


@dataclass
class UpdatePlan:
    workload: Workload
    target: str
    container_name: str
    current_image: str
    new_image: str
    reason: str


def normalize_kinds(kinds: list[str] | None) -> list[str]:
    if not kinds:
        return list(DEFAULT_KINDS)

    normalized = [kind.lower() for kind in kinds]
    invalid = [kind for kind in normalized if kind not in DEFAULT_KINDS]
    if invalid:
        choices = ", ".join(DEFAULT_KINDS)
        raise typer.BadParameter(f"invalid kind: {invalid[0]} (choose from: {choices})")
    return normalized


def parse_image_reference(image: str) -> ImageReference:
    image_part, digest = image, None
    if "@" in image:
        image_part, digest = image.rsplit("@", 1)

    registry = "docker.io"
    repository = image_part
    first_segment = image_part.split("/", 1)[0]
    if "/" in image_part and (
        "." in first_segment or ":" in first_segment or first_segment == "localhost"
    ):
        registry, repository = image_part.split("/", 1)

    if registry == "docker.io" and "/" not in repository:
        repository = f"library/{repository}"

    tag = None
    last_slash = repository.rfind("/")
    last_colon = repository.rfind(":")
    if last_colon > last_slash:
        repository, tag = repository[:last_colon], repository[last_colon + 1 :]

    return ImageReference(
        registry=registry, repository=repository, tag=tag, digest=digest
    )


def digest_from_image_id(image_id: str | None) -> str | None:
    if not image_id:
        return None
    match = re.search(r"(sha256:[0-9a-f]{64})", image_id)
    if match:
        return match.group(1)
    return None


def load_cluster_config(kubeconfig: str | None, context: str | None) -> None:
    try:
        config.load_kube_config(config_file=kubeconfig, context=context)
    except config.ConfigException:
        config.load_incluster_config()


def collect_image_pull_secrets(
    core_api: client.CoreV1Api, namespace: str, pod_spec: Any
) -> list[str]:
    secret_names = [
        item.name for item in (pod_spec.image_pull_secrets or []) if item.name
    ]
    service_account_name = pod_spec.service_account_name or "default"
    try:
        sa = core_api.read_namespaced_service_account(service_account_name, namespace)
        for item in sa.image_pull_secrets or []:
            if item.name and item.name not in secret_names:
                secret_names.append(item.name)
    except ApiException as exc:
        if exc.status != 404:
            raise
    return secret_names


def list_workloads(
    core_api: client.CoreV1Api,
    apps_api: client.AppsV1Api,
    batch_api: client.BatchV1Api,
    namespaces: Sequence[str] | None,
    kinds: list[str],
    names_filter: set[str],
    include_init_containers: bool,
) -> list[Workload]:
    scan_namespaces: list[str | None] = list(namespaces) if namespaces else [None]
    workloads: list[Workload] = []
    for namespace in scan_namespaces:
        if "deployment" in kinds:
            items = (
                apps_api.list_namespaced_deployment(namespace).items
                if namespace
                else apps_api.list_deployment_for_all_namespaces().items
            )
            for item in items:
                if names_filter and item.metadata.name not in names_filter:
                    continue
                pod_spec = item.spec.template.spec
                workloads.append(
                    build_workload(
                        core_api,
                        "deployment",
                        item.metadata.namespace,
                        item.metadata.name,
                        pod_spec,
                        include_init_containers,
                    )
                )
        if "statefulset" in kinds:
            items = (
                apps_api.list_namespaced_stateful_set(namespace).items
                if namespace
                else apps_api.list_stateful_set_for_all_namespaces().items
            )
            for item in items:
                if names_filter and item.metadata.name not in names_filter:
                    continue
                workloads.append(
                    build_workload(
                        core_api,
                        "statefulset",
                        item.metadata.namespace,
                        item.metadata.name,
                        item.spec.template.spec,
                        include_init_containers,
                    )
                )
        if "daemonset" in kinds:
            items = (
                apps_api.list_namespaced_daemon_set(namespace).items
                if namespace
                else apps_api.list_daemon_set_for_all_namespaces().items
            )
            for item in items:
                if names_filter and item.metadata.name not in names_filter:
                    continue
                workloads.append(
                    build_workload(
                        core_api,
                        "daemonset",
                        item.metadata.namespace,
                        item.metadata.name,
                        item.spec.template.spec,
                        include_init_containers,
                    )
                )
        if "cronjob" in kinds:
            items = (
                batch_api.list_namespaced_cron_job(namespace).items
                if namespace
                else batch_api.list_cron_job_for_all_namespaces().items
            )
            for item in items:
                if names_filter and item.metadata.name not in names_filter:
                    continue
                workloads.append(
                    build_workload(
                        core_api,
                        "cronjob",
                        item.metadata.namespace,
                        item.metadata.name,
                        item.spec.job_template.spec.template.spec,
                        include_init_containers,
                    )
                )
    return workloads


def build_workload(
    core_api: client.CoreV1Api,
    kind: str,
    namespace: str,
    name: str,
    pod_spec: Any,
    include_init_containers: bool,
) -> Workload:
    containers = [
        ContainerState(name=c.name, image=c.image, current_digest=None)
        for c in pod_spec.containers or []
    ]
    init_containers: list[ContainerState] = []
    if include_init_containers:
        init_containers = [
            ContainerState(name=c.name, image=c.image, current_digest=None)
            for c in (pod_spec.init_containers or [])
        ]
    return Workload(
        kind=kind,
        namespace=namespace,
        name=name,
        containers=containers,
        init_containers=init_containers,
        image_pull_secrets=collect_image_pull_secrets(core_api, namespace, pod_spec),
    )


def secret_registry_credentials(
    core_api: client.CoreV1Api, namespace: str, secret_names: list[str]
) -> dict[str, tuple[str, str]]:
    credentials: dict[str, tuple[str, str]] = {}
    for secret_name in secret_names:
        try:
            secret = core_api.read_namespaced_secret(secret_name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                continue
            raise
        if secret.type != "kubernetes.io/dockerconfigjson":
            continue
        encoded = (secret.data or {}).get(".dockerconfigjson")
        if not encoded:
            continue
        try:
            payload = json.loads(base64.b64decode(encoded).decode("utf-8"))
        except Exception:
            continue
        for registry, data in payload.get("auths", {}).items():
            username = data.get("username")
            password = data.get("password")
            auth = data.get("auth")
            if (not username or not password) and auth:
                try:
                    decoded = base64.b64decode(auth).decode("utf-8")
                    username, password = decoded.split(":", 1)
                except Exception:
                    continue
            if username and password:
                normalized = normalize_registry_key(registry)
                credentials[normalized] = (username, password)
    return credentials


def normalize_registry_key(registry: str) -> str:
    registry = registry.replace("https://", "").replace("http://", "")
    return registry.rstrip("/")


def registry_api_host(registry: str) -> str:
    normalized = normalize_registry_key(registry)
    if normalized in {"docker.io", "index.docker.io", "index.docker.io/v1"}:
        return "registry-1.docker.io"
    return normalized


def registry_credentials(
    credentials: dict[str, tuple[str, str]], registry: str
) -> tuple[str, str] | None:
    normalized = normalize_registry_key(registry)
    aliases = [normalized]
    if normalized == "docker.io":
        aliases.extend(
            ["registry-1.docker.io", "index.docker.io", "index.docker.io/v1"]
        )
    for alias in aliases:
        if alias in credentials:
            return credentials[alias]
    return None


class RegistryClient:
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.session = httpx.Client()

    def get_digest(
        self, image: ImageReference, credentials: dict[str, tuple[str, str]]
    ) -> str:
        base_url = (
            f"https://{registry_api_host(image.registry)}/v2/"
            f"{image.repository}/manifests/{image.tag_or_latest}"
        )
        response = self._request_manifest("HEAD", base_url, image, credentials)
        response.raise_for_status()
        digest = response.headers.get("Docker-Content-Digest")
        if not digest:
            response = self._request_manifest("GET", base_url, image, credentials)
            response.raise_for_status()
            digest = response.headers.get("Docker-Content-Digest")
        if not digest and self._is_manifest_response(response):
            digest = f"sha256:{hashlib.sha256(response.content).hexdigest()}"
        if not digest:
            raise RuntimeError(
                f"Digest header missing for {image.registry_repository}:{image.tag_or_latest}"
            )
        return digest

    def _request_manifest(
        self,
        method: str,
        url: str,
        image: ImageReference,
        credentials: dict[str, tuple[str, str]],
    ) -> httpx.Response:
        headers = {"Accept": MANIFEST_ACCEPT}
        auth = registry_credentials(credentials, image.registry)
        request = self.session.request
        response = request(
            method, url, headers=headers, timeout=self.timeout, auth=auth
        )
        if response.status_code != 401:
            return response

        bearer_token = self._resolve_bearer_token(response, credentials, image)
        retry_auth = auth
        if bearer_token:
            headers = {**headers, "Authorization": f"Bearer {bearer_token}"}
            retry_auth = None
        return request(
            method, url, headers=headers, timeout=self.timeout, auth=retry_auth
        )

    def _is_manifest_response(self, response: httpx.Response) -> bool:
        content_type = response.headers.get("Content-Type", "")
        return content_type.startswith("application/vnd.") and bool(response.content)

    def _resolve_bearer_token(
        self,
        response: httpx.Response,
        credentials: dict[str, tuple[str, str]],
        image: ImageReference,
    ) -> str | None:
        header = response.headers.get("Www-Authenticate", "")
        match = re.match(r"Bearer\s+(.*)", header, flags=re.IGNORECASE)
        if not match:
            return None

        params: dict[str, str] = {}
        for piece in re.split(r",\s*", match.group(1)):
            if "=" not in piece:
                continue
            key, value = piece.split("=", 1)
            params[key] = value.strip('"')
        realm = params.get("realm")
        if not realm:
            return None

        token_params = {
            "service": params.get("service"),
            "scope": params.get("scope") or f"repository:{image.repository}:pull",
        }
        auth = registry_credentials(credentials, image.registry)
        token_response = self.session.get(
            realm,
            params={k: v for k, v in token_params.items() if v},
            timeout=self.timeout,
            auth=auth,
        )
        token_response.raise_for_status()
        token = token_response.json().get("token") or token_response.json().get(
            "access_token"
        )
        if not token:
            raise RuntimeError(f"Token missing from auth response for {image.registry}")
        return token


def plan_updates(
    core_api: client.CoreV1Api,
    registry_client: RegistryClient,
    workloads: list[Workload],
) -> list[UpdatePlan]:
    plans: list[UpdatePlan] = []
    credentials_cache: dict[
        tuple[str, tuple[str, ...]], dict[str, tuple[str, str]]
    ] = {}

    for workload in workloads:
        cache_key = (workload.namespace, tuple(sorted(workload.image_pull_secrets)))
        if cache_key not in credentials_cache:
            credentials_cache[cache_key] = secret_registry_credentials(
                core_api, workload.namespace, workload.image_pull_secrets
            )
        credentials = credentials_cache[cache_key]
        for target, containers in (
            ("containers", workload.containers),
            ("initContainers", workload.init_containers),
        ):
            for container in containers:
                image = parse_image_reference(container.image)
                if image.immutable:
                    continue
                try:
                    remote_digest = registry_client.get_digest(image, credentials)
                except Exception as exc:
                    print(
                        f"WARN {workload.namespace}/{workload.kind}/{workload.name} {container.name}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                if image.digest == remote_digest:
                    continue
                plans.append(
                    UpdatePlan(
                        workload=workload,
                        target=target,
                        container_name=container.name,
                        current_image=container.image,
                        new_image=image.with_digest(remote_digest),
                        reason="remote digest changed",
                    )
                )
    return plans


def apply_updates(
    apps_api: client.AppsV1Api, batch_api: client.BatchV1Api, plans: list[UpdatePlan]
) -> None:
    grouped: dict[tuple[str, str, str], list[UpdatePlan]] = {}
    for plan in plans:
        key = (plan.workload.kind, plan.workload.namespace, plan.workload.name)
        grouped.setdefault(key, []).append(plan)

    for (_, namespace, name), items in grouped.items():
        workload = items[0].workload
        patch = build_patch(workload, items)
        if workload.kind == "deployment":
            apps_api.patch_namespaced_deployment(
                name=name, namespace=namespace, body=patch
            )
        elif workload.kind == "statefulset":
            apps_api.patch_namespaced_stateful_set(
                name=name, namespace=namespace, body=patch
            )
        elif workload.kind == "daemonset":
            apps_api.patch_namespaced_daemon_set(
                name=name, namespace=namespace, body=patch
            )
        elif workload.kind == "cronjob":
            batch_api.patch_namespaced_cron_job(
                name=name, namespace=namespace, body=patch
            )


def build_patch(workload: Workload, plans: list[UpdatePlan]) -> dict[str, Any]:
    image_map = {(plan.target, plan.container_name): plan.new_image for plan in plans}

    def convert(containers: list[ContainerState], target: str) -> list[dict[str, str]]:
        rendered: list[dict[str, str]] = []
        for container in containers:
            rendered.append(
                {
                    "name": container.name,
                    "image": image_map.get((target, container.name), container.image),
                }
            )
        return rendered

    pod_spec: dict[str, Any] = {
        "containers": convert(workload.containers, "containers")
    }
    if workload.init_containers:
        pod_spec["initContainers"] = convert(workload.init_containers, "initContainers")

    if workload.kind == "cronjob":
        return {"spec": {"jobTemplate": {"spec": {"template": {"spec": pod_spec}}}}}
    return {"spec": {"template": {"spec": pod_spec}}}


def print_plans(plans: list[UpdatePlan], apply: bool) -> None:
    if not plans:
        print("No image updates found.")
        return
    mode = "APPLY" if apply else "DRY-RUN"
    for plan in plans:
        print(
            f"[{mode}] {plan.workload.namespace}/{plan.workload.kind}/{plan.workload.name} "
            f"{plan.container_name}: {plan.current_image} -> {plan.new_image}"
        )


@app.callback(invoke_without_command=True)
def run(
    namespace: Annotated[
        list[str] | None,
        typer.Option(help="Namespace to scan. Repeatable.", show_default=False),
    ] = None,
    kind: Annotated[
        list[str] | None,
        typer.Option(help="Workload kinds to scan. Repeatable.", show_default=False),
    ] = None,
    workload: Annotated[
        list[str] | None,
        typer.Option(
            help="Specific workload name to include. Repeatable.", show_default=False
        ),
    ] = None,
    include_init_containers: Annotated[
        bool,
        typer.Option(help="Check initContainers too."),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option(help="Patch workloads instead of printing a dry-run plan."),
    ] = False,
    kubeconfig: Annotated[
        str | None,
        typer.Option(help="Path to kubeconfig file.", show_default=False),
    ] = None,
    context: Annotated[
        str | None,
        typer.Option(help="Kubeconfig context name.", show_default=False),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(help="HTTP timeout for registry requests in seconds."),
    ] = 15.0,
) -> None:
    kinds = normalize_kinds(kind)
    load_cluster_config(kubeconfig, context)

    core_api = client.CoreV1Api()
    apps_api = client.AppsV1Api()
    batch_api = client.BatchV1Api()

    workloads = list_workloads(
        core_api=core_api,
        apps_api=apps_api,
        batch_api=batch_api,
        namespaces=namespace,
        kinds=kinds,
        names_filter=set(workload or []),
        include_init_containers=include_init_containers,
    )

    plans = plan_updates(core_api, RegistryClient(timeout=timeout), workloads)
    print_plans(plans, apply=apply)
    if apply and plans:
        apply_updates(apps_api, batch_api, plans)
        print(f"Applied {len(plans)} container image update(s).")


if __name__ == "__main__":
    app()
