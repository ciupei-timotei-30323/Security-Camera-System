#!/usr/bin/env python3
"""Tests for scripts/init_env.py without network or Docker access."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import init_env  # noqa: E402
from init_env import EnvFile, Options, Provisioner, format_value, parse_value  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    template = REPO_ROOT / "esp32-alert-terminal" / "include" / "config.example.h"
    include = tmp_path / "esp32-alert-terminal" / "include"
    include.mkdir(parents=True)
    (include / "config.example.h").write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".env\n.env.*\n!.env.example\n/dist/\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "EXTERNAL_AUTH_URL=https://security-camera-auth.workers.dev\n", encoding="utf-8"
    )
    return tmp_path


def provision(root: Path, systems: list[str], **kwargs) -> Provisioner:
    options = Options(
        root=root,
        systems=systems,
        rotate=kwargs.pop("rotate", False),
        interactive=False,
        lan_host=kwargs.pop("lan_host", "10.0.0.5"),
        wifi_ssid=kwargs.pop("wifi_ssid", "HomeNet"),
        wifi_password=kwargs.pop("wifi_password", "wifi-secret"),
        provision=kwargs.pop("provision", False),
    )
    assert not kwargs
    result = Provisioner(options)
    result.run()
    result.write_all()
    return result


def test_script_starts_with_shebang() -> None:
    assert (REPO_ROOT / "scripts" / "init_env.py").read_bytes().startswith(
        b"#!/usr/bin/env python3\n"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain", "plain"),
        ('"double quoted"', "double quoted"),
        ("'single quoted'", "single quoted"),
        ("value # inline comment", "value"),
        ("", ""),
        ('"with \\"escape\\""', 'with "escape"'),
    ],
)
def test_parse_value(raw: str, expected: str) -> None:
    assert parse_value(raw) == expected


def test_format_value_keeps_compose_interpolation_safe() -> None:
    assert format_value("sk_pi_abc-123") == "sk_pi_abc-123"
    assert format_value("pa$$word") == "'pa$$word'"
    assert format_value("") == ""


def test_outbound_requests_use_custom_user_agent(monkeypatch) -> None:
    requests = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return b'{"success": true, "result": {}}'

    def fake_urlopen(request, timeout):
        requests.append(request)
        return FakeResponse()

    monkeypatch.setattr(init_env, "urlopen", fake_urlopen)
    init_env.cloudflare_api("api-token", "GET", "/accounts/example")
    init_env.worker_provision_request("https://worker.example", "internal-secret", {})

    assert len(requests) == 2
    assert all(
        request.get_header("User-agent") == "security-camera-provisioner/1.0"
        for request in requests
    )


def test_envfile_preserves_comments_and_collapses_duplicate_keys(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("# comment\nA=1\nA=2\n", encoding="utf-8")
    env = EnvFile(path)
    env.set("A", "3")
    env.set("B", "4")
    assert env.to_text() == "# comment\nA=3\nB=4\n"


def test_generates_local_postgres_and_lan_device_targets(repo: Path) -> None:
    result = provision(repo, ["sys-001"])
    root = EnvFile(repo / ".env")
    password = root.get("POSTGRES_PASSWORD")
    assert password and len(password) >= 32
    assert root.get("DB_URL") == (
        "Host=postgres;Port=5432;Database=security_camera;Username=security_camera;"
        f"Password={password};SSL Mode=Disable"
    )
    assert root.get("NEON_DB_URL") is None
    assert not (repo / "external-auth-service" / ".env").exists()
    assert root.get("SYSTEM_ID") == "sys-001"

    pi_env = EnvFile(repo / "dist/devices/sys-001/pi.env")
    assert pi_env.get("BACKEND_URL") == "http://10.0.0.5:8080"
    assert pi_env.get("RTSP_HOST") == "10.0.0.5"

    config = (repo / "dist/devices/sys-001/config.h").read_text(encoding="utf-8")
    assert init_env.find_define(config, "MQTT_HOST") == "10.0.0.5"
    assert "#define MQTT_PORT 1883" in config
    assert '#define MQTT_USE_TLS false' in config
    assert init_env.find_define(config, "FALLBACK_STATUS_URL") == (
        "http://10.0.0.5:8080/api/device/status"
    )
    assert result.report.files


def test_second_run_preserves_generated_secrets_and_files(repo: Path) -> None:
    provision(repo, ["sys-001"])
    paths = [
        ".env",
        "frontend/.env.local",
        "dist/devices/sys-001/pi.env",
        "dist/devices/sys-001/config.h",
    ]
    before = {path: (repo / path).read_bytes() for path in paths}
    provision(repo, ["sys-001"])
    assert {path: (repo / path).read_bytes() for path in paths} == before


def test_rotating_secrets_updates_database_password(repo: Path) -> None:
    provision(repo, ["sys-001"])
    original = EnvFile(repo / ".env").get("POSTGRES_PASSWORD")
    result = provision(repo, ["sys-001"], rotate=True)
    root = EnvFile(repo / ".env")
    assert root.get("POSTGRES_PASSWORD") != original
    assert f"Password={root.get('POSTGRES_PASSWORD')}" in (root.get("DB_URL") or "")
    assert any(key == "POSTGRES_PASSWORD" for _, key in result.report.rotated)


def test_local_factory_network_provisioning_keeps_admin_secrets_off_edge(repo: Path, monkeypatch) -> None:
    for key, value in {
        "CLOUDFLARE_API_TOKEN": "technician-api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "PUBLIC_DOMAIN": "camera.example.com",
        "PROVISIONING_API_SECRET": "provisioning-secret",
        "TENANT_CONFIG_READ_SECRET": "tenant-read-secret",
        "INTERNAL_API_SECRET": "internal-secret",
    }.items():
        monkeypatch.setenv(key, value)

    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_cloudflare(token: str, method: str, path: str, body=None):
        assert token == "technician-api-token"
        calls.append((method, path, body))
        if method == "POST" and path.endswith("/cfd_tunnel"):
            return {"id": "tunnel-123", "name": "sys-001"}
        if method == "GET" and path.endswith("/cfd_tunnel?name=sys-001"):
            return []
        if path.endswith("/cfd_tunnel/tunnel-123/token"):
            return "tunnel-token"
        if method == "GET" and path.endswith(
            "/access/service_tokens?name=security-camera-bff"
        ):
            return []
        if method == "POST" and path.endswith("/access/service_tokens"):
            return {
                "id": "shared-access-token-123",
                "name": "security-camera-bff",
                "client_id": "client-id",
                "client_secret": "client-secret",
            }
        if method == "POST" and path.endswith("/access/apps"):
            return {"id": "access-app-123", "domain": "sys-001-api.camera.example.com"}
        if method == "GET" and "/dns_records?" in path:
            return []
        if method == "GET" and path.endswith("/access/apps?domain=sys-001-api%2Ecamera%2Eexample%2Ecom"):
            return []
        if method == "GET" and path.endswith("/policies"):
            return []
        return {}

    provision_payloads: list[dict[str, object]] = []
    monkeypatch.setattr(init_env, "cloudflare_api", fake_cloudflare)
    monkeypatch.setattr(
        init_env,
        "worker_provision_request",
        lambda url, secret, payload: provision_payloads.append(payload),
    )

    result = provision(repo, ["sys-001"], provision=True)
    root = EnvFile(repo / ".env")
    technician = EnvFile(repo / "dist/provisioning/sys-001/technician.env")
    frontend = EnvFile(repo / "frontend/.env.local")
    assert root.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-123"
    assert root.get("CLOUDFLARE_TUNNEL_TOKEN") == "tunnel-token"
    assert root.get("DB_URL").startswith("Host=postgres;")
    assert root.get("CLOUDFLARE_API_TOKEN") is None
    assert technician.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-123"
    assert technician.get("CLOUDFLARE_TUNNEL_TOKEN") == "tunnel-token"
    assert technician.get("FACTORY_ADMIN_PASSWORD")
    assert frontend.get("CF_ACCESS_CLIENT_ID") == "client-id"
    assert frontend.get("CF_ACCESS_CLIENT_SECRET") == "client-secret"
    assert frontend.get("CF_ACCESS_SERVICE_TOKEN_ID") == "shared-access-token-123"
    assert "technician-api-token" not in (repo / ".env").read_text(encoding="utf-8")
    assert provision_payloads[0]["backendUrl"] == "https://sys-001-api.camera.example.com"
    assert provision_payloads[0]["mediamtxUrl"] == "https://sys-001-cam.camera.example.com"
    assert provision_payloads[0]["mqttWsUrl"] == "wss://sys-001-mqtt.camera.example.com/mqtt"
    assert provision_payloads[0]["piApiKey"] == root.get("PiAuth__ApiKey")
    assert any("/cfd_tunnel/tunnel-123/configurations" in path for _, path, _ in calls)
    assert len([item for item in calls if "/dns_records" in item[1] and item[0] == "POST"]) == 3
    policy_payloads = [
        body
        for method, path, body in calls
        if method == "POST" and path.endswith("/access/apps/access-app-123/policies")
    ]
    assert policy_payloads == [
        {
            "name": "Vercel BFF sys-001",
            "decision": "non_identity",
            "precedence": 1,
            "include": [{"service_token": {"token_id": "shared-access-token-123"}}],
        }
    ]
    assert result.technician_env is not None
    assert result.technician_env.path.stat().st_mode & 0o777 == 0o600
    assert result.frontend_env.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("tunnel_source", "system"),
    [("env", "sys-001"), ("cloudflare", "sys-001"), ("stale-env", "sys-002")],
)
def test_provision_retry_reuses_cloudflare_resources_and_recovers_tunnel_token(
    repo: Path, monkeypatch, tunnel_source: str, system: str
) -> None:
    for key, value in {
        "CLOUDFLARE_API_TOKEN": "technician-api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "PUBLIC_DOMAIN": "camera.example.com",
        "PROVISIONING_API_SECRET": "provisioning-secret",
        "TENANT_CONFIG_READ_SECRET": "tenant-read-secret",
        "INTERNAL_API_SECRET": "internal-secret",
    }.items():
        monkeypatch.setenv(key, value)

    root_env_path = repo / ".env"
    if tunnel_source in ("env", "stale-env"):
        existing_tunnel_id = "tunnel-123" if tunnel_source == "env" else "sys-001-tunnel"
        existing_tunnel_token = "" if tunnel_source == "env" else "stale-sys-001-token"
        root_env_path.write_text(
            root_env_path.read_text(encoding="utf-8")
            + f"CLOUDFLARE_TUNNEL_ID={existing_tunnel_id}\n"
            + f"CLOUDFLARE_TUNNEL_TOKEN={existing_tunnel_token}\n",
            encoding="utf-8",
        )
    technician_path = repo / f"dist/provisioning/{system}/technician.env"
    technician_path.parent.mkdir(parents=True)
    technician_path.write_text(
        "CF_ACCESS_SERVICE_TOKEN_ID=access-token-123\n"
        "CF_ACCESS_CLIENT_ID=client-id\n"
        "CF_ACCESS_CLIENT_SECRET=client-secret\n",
        encoding="utf-8",
    )
    frontend_path = repo / "frontend" / ".env.local"
    frontend_path.parent.mkdir(parents=True, exist_ok=True)
    frontend_path.write_text(
        "CF_ACCESS_SERVICE_TOKEN_ID=shared-access-token-123\n"
        "CF_ACCESS_CLIENT_ID=shared-client-id\n"
        "CF_ACCESS_CLIENT_SECRET=shared-client-secret\n",
        encoding="utf-8",
    )

    calls: list[tuple[str, str, dict[str, object] | None]] = []
    provision_payloads: list[dict[str, object]] = []
    existing_app_id = "fef97a1a-27c1-437d-8983-3679991505e9"
    policy_path = f"/accounts/account-123/access/apps/{existing_app_id}/policies"
    existing_policies = [
        {
            "id": "policy-123",
            "decision": "non_identity",
            "include": [{"service_token": "shared-access-token-123"}],
        }
    ]

    def fake_cloudflare(token: str, method: str, path: str, body=None):
        assert token == "technician-api-token"
        calls.append((method, path, body))
        if method == "GET" and path.endswith(f"/cfd_tunnel?name={system}"):
            return [{"id": "tunnel-123", "name": system}]
        if method == "GET" and path.endswith("/cfd_tunnel/tunnel-123/token"):
            return "recovered-tunnel-token"
        if method == "GET" and path.endswith(
            "/access/service_tokens?name=security-camera-bff"
        ):
            return [{
                "id": "shared-access-token-123",
                "name": "security-camera-bff",
                "client_id": "shared-client-id",
            }]
        if method == "GET" and "/dns_records?" in path:
            return []
        if method == "GET" and path.endswith(
            f"/access/apps?domain={system}-api%2Ecamera%2Eexample%2Ecom"
        ):
            return [{"id": existing_app_id, "domain": f"{system}-api.camera.example.com"}]
        if method == "GET" and path.endswith(policy_path):
            return existing_policies
        if method == "PUT" and path.endswith(f"{policy_path}/policy-123"):
            existing_policies[:] = [{"id": "policy-123", **body}]
        return {}

    monkeypatch.setattr(init_env, "cloudflare_api", fake_cloudflare)
    def fake_worker(_url, _secret, payload):
        provision_payloads.append(payload)
        if tunnel_source == "stale-env" and len(provision_payloads) == 1:
            raise RuntimeError("simulated Worker provisioning failure")

    monkeypatch.setattr(init_env, "worker_provision_request", fake_worker)

    if tunnel_source == "stale-env":
        with pytest.raises(RuntimeError, match="simulated Worker provisioning failure"):
            provision(repo, [system], provision=True)
    else:
        provision(repo, [system], provision=True)
    provision(repo, [system], provision=True)

    root = EnvFile(root_env_path)
    technician = EnvFile(technician_path)
    if tunnel_source == "env":
        assert root.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-123"
        assert root.get("CLOUDFLARE_TUNNEL_TOKEN") == "recovered-tunnel-token"
    elif tunnel_source == "stale-env":
        assert root.get("CLOUDFLARE_TUNNEL_ID") == "sys-001-tunnel"
        assert root.get("CLOUDFLARE_TUNNEL_TOKEN") == "stale-sys-001-token"
    assert technician.get("CF_ACCESS_SERVICE_TOKEN_ID") == "access-token-123"
    app_lookup = (
        "GET",
        f"/accounts/account-123/access/apps?domain={system}-api%2Ecamera%2Eexample%2Ecom",
        None,
    )
    policy_update = (
        "PUT",
        f"/accounts/account-123/access/apps/{existing_app_id}/policies/policy-123",
        {
            "name": f"Vercel BFF {system}",
            "decision": "non_identity",
            "precedence": 1,
            "include": [{"service_token": {"token_id": "shared-access-token-123"}}],
        },
    )
    assert app_lookup in calls
    assert policy_update in calls
    policy_updates = [
        call for call in calls if call[0] == "PUT" and call[1].endswith("/policies/policy-123")
    ]
    token_fetches = [
        call
        for call in calls
        if call[0] == "GET" and call[1].endswith("/cfd_tunnel/tunnel-123/token")
    ]
    assert len(policy_updates) == 1
    assert len(token_fetches) == 1
    assert not any(
        method == "POST"
        and (
            path.endswith("/cfd_tunnel")
            or path.endswith("/access/service_tokens")
            or path.endswith("/access/apps")
        )
        for method, path, _ in calls
    )
    assert (
        "GET",
        f"/accounts/account-123/cfd_tunnel?name={system}",
        None,
    ) in calls
    tunnel_configs = [
        body
        for method, path, body in calls
        if method == "PUT" and path.endswith("/cfd_tunnel/tunnel-123/configurations")
    ]
    assert len(tunnel_configs) == 2
    assert tunnel_configs[0]["config"]["ingress"][0]["hostname"] == (
        f"{system}-api.camera.example.com"
    )
    assert not any(
        method == "POST" and path.endswith("/cfd_tunnel")
        for method, path, _ in calls
    )
    if tunnel_source == "stale-env":
        assert provision_payloads[0]["systemId"] == "sys-002"


def test_sequential_tenants_use_distinct_tunnels_and_one_shared_bff_token(
    repo: Path, monkeypatch
) -> None:
    for key, value in {
        "CLOUDFLARE_API_TOKEN": "technician-api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "PUBLIC_DOMAIN": "camera.example.com",
        "PROVISIONING_API_SECRET": "provisioning-secret",
        "TENANT_CONFIG_READ_SECRET": "tenant-read-secret",
        "INTERNAL_API_SECRET": "internal-secret",
    }.items():
        monkeypatch.setenv(key, value)

    calls: list[tuple[str, str, dict[str, object] | None]] = []
    shared_tokens: list[dict[str, str]] = []
    tunnel_ids = {"sys-001": "tunnel-001", "sys-002": "tunnel-002"}
    provision_payloads: list[dict[str, object]] = []

    def fake_cloudflare(token: str, method: str, path: str, body=None):
        assert token == "technician-api-token"
        calls.append((method, path, body))
        if method == "GET" and "/cfd_tunnel?name=" in path:
            return []
        if method == "POST" and path.endswith("/cfd_tunnel"):
            assert body is not None
            system = str(body["name"])
            return {"id": tunnel_ids[system], "name": system}
        if method == "GET" and path.endswith("/token"):
            tunnel_id = path.rsplit("/", 2)[-2]
            return f"token-for-{tunnel_id}"
        if path.endswith("/access/service_tokens?name=security-camera-bff") and method == "GET":
            return list(shared_tokens)
        if path.endswith("/access/service_tokens") and method == "POST":
            shared = {
                "id": "shared-bff-token",
                "name": "security-camera-bff",
                "client_id": "shared-client-id",
                "client_secret": "shared-client-secret",
            }
            shared_tokens.append(shared)
            return shared
        if method == "GET" and "/dns_records?" in path:
            return []
        if method == "GET" and "/access/apps?domain=" in path:
            return []
        if method == "POST" and path.endswith("/access/apps"):
            assert body is not None
            return {
                "id": f"app-{body['domain'].split('-')[0]}",
                "domain": body["domain"],
            }
        if method == "GET" and path.endswith("/policies"):
            return []
        return {}

    monkeypatch.setattr(init_env, "cloudflare_api", fake_cloudflare)
    monkeypatch.setattr(
        init_env,
        "worker_provision_request",
        lambda _url, _secret, payload: provision_payloads.append(payload),
    )

    provision(repo, ["sys-001"], provision=True)
    provision(repo, ["sys-002"], provision=True)

    state_001 = EnvFile(repo / "dist/provisioning/sys-001/technician.env")
    state_002 = EnvFile(repo / "dist/provisioning/sys-002/technician.env")
    frontend = EnvFile(repo / "frontend/.env.local")
    root = EnvFile(repo / ".env")
    assert state_001.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-001"
    assert state_001.get("CLOUDFLARE_TUNNEL_TOKEN") == "token-for-tunnel-001"
    assert state_002.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-002"
    assert state_002.get("CLOUDFLARE_TUNNEL_TOKEN") == "token-for-tunnel-002"
    assert root.get("CLOUDFLARE_TUNNEL_ID") == "tunnel-001"
    assert root.get("CLOUDFLARE_TUNNEL_TOKEN") == "token-for-tunnel-001"
    assert frontend.get("CF_ACCESS_SERVICE_TOKEN_ID") == "shared-bff-token"
    assert frontend.get("CF_ACCESS_CLIENT_ID") == "shared-client-id"
    assert frontend.get("CF_ACCESS_CLIENT_SECRET") == "shared-client-secret"
    assert len(shared_tokens) == 1
    assert [payload["systemId"] for payload in provision_payloads] == ["sys-001", "sys-002"]

    tunnel_config_targets = [
        path.split("/cfd_tunnel/", 1)[1].split("/", 1)[0]
        for method, path, _ in calls
        if method == "PUT" and "/cfd_tunnel/" in path and path.endswith("/configurations")
    ]
    assert tunnel_config_targets == ["tunnel-001", "tunnel-002"]
    dns_creates = [
        body
        for method, path, body in calls
        if method == "POST" and "/dns_records" in path
    ]
    assert len(dns_creates) == 6
    assert {
        (record["name"], record["content"])
        for record in dns_creates
    } == {
        (f"{system}-{kind}.camera.example.com", f"{tunnel_ids[system]}.cfargotunnel.com")
        for system in ("sys-001", "sys-002")
        for kind in ("api", "cam", "mqtt")
    }

    policy_bodies = [
        body
        for method, path, body in calls
        if method == "POST" and path.endswith("/policies")
    ]
    assert len(policy_bodies) == 2
    assert all(
        body["include"] == [{"service_token": {"token_id": "shared-bff-token"}}]
        for body in policy_bodies
    )


def test_tunnel_id_collision_aborts_before_ingress_or_dns_mutation(
    repo: Path, monkeypatch
) -> None:
    for key, value in {
        "CLOUDFLARE_API_TOKEN": "technician-api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "PUBLIC_DOMAIN": "camera.example.com",
        "PROVISIONING_API_SECRET": "provisioning-secret",
        "TENANT_CONFIG_READ_SECRET": "tenant-read-secret",
        "INTERNAL_API_SECRET": "internal-secret",
    }.items():
        monkeypatch.setenv(key, value)

    owner_state = repo / "dist/provisioning/sys-001/technician.env"
    owner_state.parent.mkdir(parents=True)
    owner_state.write_text("CLOUDFLARE_TUNNEL_ID=tunnel-shared\n", encoding="utf-8")
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_cloudflare(token: str, method: str, path: str, body=None):
        assert token == "technician-api-token"
        calls.append((method, path, body))
        if method == "GET" and path.endswith("/cfd_tunnel?name=sys-002"):
            return [{"id": "tunnel-shared", "name": "sys-002"}]
        return {}

    monkeypatch.setattr(init_env, "cloudflare_api", fake_cloudflare)

    with pytest.raises(RuntimeError, match="already recorded for sys-001"):
        provision(repo, ["sys-002"], provision=True)

    assert not any(method in {"PUT", "POST"} for method, _, _ in calls)


def test_wrong_named_tunnel_aborts_before_ingress_or_dns_mutation(
    repo: Path, monkeypatch
) -> None:
    for key, value in {
        "CLOUDFLARE_API_TOKEN": "technician-api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account-123",
        "CLOUDFLARE_ZONE_ID": "zone-123",
        "PUBLIC_DOMAIN": "camera.example.com",
        "PROVISIONING_API_SECRET": "provisioning-secret",
        "TENANT_CONFIG_READ_SECRET": "tenant-read-secret",
        "INTERNAL_API_SECRET": "internal-secret",
    }.items():
        monkeypatch.setenv(key, value)

    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_cloudflare(token: str, method: str, path: str, body=None):
        assert token == "technician-api-token"
        calls.append((method, path, body))
        if method == "GET" and path.endswith("/cfd_tunnel?name=sys-002"):
            return [{"id": "tunnel-001", "name": "sys-001"}]
        return {}

    monkeypatch.setattr(init_env, "cloudflare_api", fake_cloudflare)

    with pytest.raises(RuntimeError, match="non-matching tunnels"):
        provision(repo, ["sys-002"], provision=True)

    assert not any(method in {"PUT", "POST"} for method, _, _ in calls)


def test_provisioning_requires_single_site(repo: Path) -> None:
    with pytest.raises(SystemExit):
        init_env.main(
            ["--repo-root", str(repo), "--systems", "sys-001,sys-002", "--provision", "-y"]
        )


def test_check_passes_for_generated_files(repo: Path) -> None:
    provision(repo, ["sys-001"])
    assert init_env.run_check(repo, ["sys-001"]) == 0
