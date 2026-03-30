import hashlib

from typer.testing import CliRunner

from kube_image_updater.cli import (
    RegistryClient,
    app,
    digest_from_image_id,
    normalize_kinds,
    parse_image_reference,
    registry_api_host,
)


class DummyResponse:
    def __init__(
        self,
        status_code: int,
        headers: dict[str, str] | None = None,
        content: bytes = b"",
        payload: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content
        self.payload = payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self) -> dict[str, str]:
        return self.payload


runner = CliRunner()


def test_parse_docker_hub_image_defaults_registry_and_library() -> None:
    ref = parse_image_reference("nginx:1.27")
    assert ref.registry == "docker.io"
    assert ref.repository == "library/nginx"
    assert ref.tag == "1.27"
    assert ref.digest is None


def test_parse_private_registry_image() -> None:
    ref = parse_image_reference("ghcr.io/acme/demo:2026.03")
    assert ref.registry == "ghcr.io"
    assert ref.repository == "acme/demo"
    assert ref.tag == "2026.03"


def test_digest_from_image_id_extracts_sha256() -> None:
    digest = digest_from_image_id(
        "docker-pullable://nginx@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    )
    assert (
        digest
        == "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    )


def test_registry_client_falls_back_to_get_when_head_lacks_digest() -> None:
    client = RegistryClient(timeout=1.0)
    calls: list[str] = []

    def fake_request(method: str, url: str, **_: object) -> DummyResponse:
        calls.append(method)
        if method == "HEAD":
            return DummyResponse(200, {})
        return DummyResponse(200, {"Docker-Content-Digest": "sha256:abc"})

    client.session.request = fake_request  # type: ignore[method-assign]

    digest = client.get_digest(parse_image_reference("nginx:1.27"), {})

    assert digest == "sha256:abc"
    assert calls == ["HEAD", "GET"]


def test_registry_client_hashes_manifest_body_when_header_is_missing() -> None:
    client = RegistryClient(timeout=1.0)
    manifest = (
        b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
    )

    def fake_request(method: str, url: str, **_: object) -> DummyResponse:
        if method == "HEAD":
            return DummyResponse(200, {})
        return DummyResponse(
            200,
            {"Content-Type": "application/vnd.oci.image.manifest.v1+json"},
            manifest,
        )

    client.session.request = fake_request  # type: ignore[method-assign]

    digest = client.get_digest(parse_image_reference("nginx:1.27"), {})

    assert digest == f"sha256:{hashlib.sha256(manifest).hexdigest()}"


def test_registry_client_retries_bearer_auth_without_basic_auth_header() -> None:
    client = RegistryClient(timeout=1.0)
    calls: list[tuple[str, str | None, tuple[str, str] | None]] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        **_: object,
    ) -> DummyResponse:
        authorization = None if headers is None else headers.get("Authorization")
        calls.append((method, authorization, auth))
        if len(calls) == 1:
            return DummyResponse(
                401,
                {
                    "Www-Authenticate": (
                        'Bearer realm="https://ghcr.io/token",'
                        'service="ghcr.io",'
                        'scope="repository:acme/demo:pull"'
                    )
                },
            )
        return DummyResponse(200, {"Docker-Content-Digest": "sha256:def"})

    def fake_get(
        url: str, auth: tuple[str, str] | None = None, **_: object
    ) -> DummyResponse:
        assert url == "https://ghcr.io/token"
        assert auth == ("user", "pass")
        return DummyResponse(200, payload={"token": "abc"})

    client.session.request = fake_request  # type: ignore[method-assign]
    client.session.get = fake_get  # type: ignore[method-assign]

    digest = client.get_digest(
        parse_image_reference("ghcr.io/acme/demo:latest"),
        {"ghcr.io": ("user", "pass")},
    )

    assert digest == "sha256:def"
    assert calls == [
        ("HEAD", None, ("user", "pass")),
        ("HEAD", "Bearer abc", None),
    ]


def test_registry_api_host_uses_registry_one_for_docker_hub() -> None:
    assert registry_api_host("docker.io") == "registry-1.docker.io"


def test_normalize_kinds_defaults_to_all_supported_kinds() -> None:
    assert normalize_kinds(None) == [
        "deployment",
        "statefulset",
        "daemonset",
        "cronjob",
    ]


def test_typer_help_includes_existing_options() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "--namespace" in result.stdout
    assert "Check initContainers" in result.stdout
    assert "too." in result.stdout
