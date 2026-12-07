#!/usr/bin/env python3
"""Provision and synchronize every environment/config file in this repository.

Generates and keeps in sync:

    .env                              customer edge Compose stack and local PostgreSQL
    frontend/.env.local               local `next dev`; BFF/Worker connection settings
    dist/devices/<systemId>/pi.env    Security-Camera-Pi settings
    dist/devices/<systemId>/config.h  esp32-alert-terminal config (X-Api-Key, MQTT, Wi-Fi)
    dist/provisioning/<systemId>/technician.env
                                      factory-admin credentials and that tenant's tunnel state

Design rules (see Security-Camera-Backend/Services/Security/ProductionSecretValidator.cs):

* Idempotent. Existing, non-placeholder values are preserved verbatim; only missing
  values are generated, so re-running with everything configured changes nothing.
* Every generated secret is `secrets.token_urlsafe(32)`: 32 bytes of CSPRNG entropy,
  base64url-encoded, so it can never collide with the repository's `dev-*`,
  `factory-pass-*` or `change-me*` placeholders that make the backend refuse to boot
  outside Development.
* `--rotate` regenerates edge secrets (JWT, BFF session key, internal API secret, MQTT
  passwords, Pi / alert-terminal keys); with `--provision`, it also rotates the
  technician-stored factory-admin password.
* Neon and Cloudflare administrator credentials are never written to edge files. The optional
  `--provision` workflow reads them from the technician's process environment.
* Cloudflare tunnel IDs/tokens are tenant-scoped; the BFF Access service token is shared in
  `frontend/.env.local`.
* Only values that cannot be generated are prompted for: external-auth Worker URL, LAN address,
  Wi-Fi credentials, and the dashboard URL. A prompt is skipped when a usable value already
  exists, and `--non-interactive` never prompts.
* Remote/device actions stay opt-in: `--push-pi user@host --system <id>` and
  `--flash-esp32 --system <id>`.
* Every generated file is written atomically with mode 0600, and `.gitignore`
  coverage is verified (a missing rule is appended, or `--check` reports it).

Standard library only; Python 3.9+.

Examples:
    scripts/init_env.py
    scripts/init_env.py --systems sys-001 --provision
    scripts/init_env.py --non-interactive
    scripts/init_env.py --rotate
    scripts/init_env.py --check
    scripts/init_env.py --push-pi pi@cam-001 --system sys-001
    scripts/init_env.py --flash-esp32 --system sys-001
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------------------------

DEFAULT_SYSTEMS = "sys-001"

# Mirrors frontend/lib/edge-router.ts:SYSTEM_ID_PATTERN, so a generated id is usable as a
# MediaMTX path and tenant registry key.
SYSTEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# .NET configuration keys carry `__` and often a hyphenated system id (`PiAuth__Systems__sys-001`),
# so the key pattern has to accept `-` and `.` beyond the POSIX shell set.
ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*?)\s*$")
# Values matching this can be written without quotes.
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")

# Exactly the prefixes ProductionSecretValidator rejects.
FORBIDDEN_PREFIXES = (
    "dev-only-",
    "dev-pi-key-",
    "dev-alert-terminal-key-",
    "factory-pass-",
    "dev-only-jwt-secret-",
    "change-me",
    "replace-me",
)
FORBIDDEN_EXACT = (
    "changeme",
    "cam-0000-xxxx",
    "cam-0000-dev1",
    "your-ssid",
    "your-wifi-password",
    "https://external-auth.example.workers.dev",
)

# Any child of ExternalAuth:StubAccounts makes the backend refuse to start outside Development.
FORBIDDEN_KEY_PREFIXES = ("ExternalAuth__StubAccounts__", "ExternalAuth__StubAccounts:")

DEFAULT_LAN_HOST = "192.168.1.10"
DEFAULT_BACKEND_PORT = 8080
DEFAULT_RTSP_PORT = 8554
DEFAULT_LOCAL_EXTERNAL_AUTH = ""
# mosquitto/acl hard-codes these two usernames, so they are not configurable.
DEFAULT_MQTT_BACKEND_USER = "backend"
DEFAULT_MQTT_CLIENT_USER = "dashboard"

MOSQUITTO_VOLUME = "security-camera-mosquitto-data"
POSTGRES_VOLUME = "security-camera-postgres-data"
DEFAULT_PI_SERVICE = "security-camera-pi"
DEFAULT_TUNNEL_API_SERVICE = "http://security-camera-backend:8080"
DEFAULT_TUNNEL_CAMERA_SERVICE = "http://mediamtx:8889"
DEFAULT_TUNNEL_MQTT_SERVICE = "http://mosquitto:9001"

# String-valued defines this script owns in esp32-alert-terminal/include/config.h.
CONFIG_H_STRING_DEFINES = (
    "WIFI_SSID",
    "WIFI_PASSWORD",
    "SYSTEM_ID",
    "MQTT_HOST",
    "MQTT_USERNAME",
    "MQTT_PASSWORD",
    "FALLBACK_STATUS_URL",
    "FALLBACK_API_KEY",
)

GENERATED_MARKER = "GENERATED by scripts/init_env.py"


# ---------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def new_secret() -> str:
    """32 bytes from the CSPRNG, base64url-encoded (43 chars, no quoting needed)."""
    return secrets.token_urlsafe(32)


def new_pi_key() -> str:
    return "sk_pi_" + secrets.token_urlsafe(32)


def new_terminal_key() -> str:
    return "sk_term_" + secrets.token_urlsafe(32)


def new_device_code() -> str:
    """`CAM-XXXX-XXXX`, printed on the hardware. Crockford-ish: no 0/O/1/I."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

    def block() -> str:
        return "".join(secrets.choice(alphabet) for _ in range(4))

    return f"CAM-{block()}-{block()}"


def parse_value(raw: str) -> str:
    """Turn the right-hand side of a KEY=VALUE line into its literal value."""
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith("#"):
        return ""
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        inner = raw[1:-1]
        if raw[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    # Unquoted values may carry an inline comment (`KEY=value # note`).
    for marker in (" #", "\t#"):
        if marker in raw:
            raw = raw.split(marker, 1)[0]
    return raw.strip()


def format_value(value: str) -> str:
    """Render a value for a .env file, quoting only when necessary.

    Single quotes are preferred for values containing `$` because Docker Compose performs
    interpolation inside double-quoted (and unquoted) .env values but not inside single ones.
    """
    if value == "":
        return ""
    if SAFE_VALUE_RE.match(value):
        return value
    if "'" not in value and "\n" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def is_placeholder(value: str | None) -> bool:
    """True when a value is missing or one of the repository's shipped placeholders."""
    if value is None:
        return True
    trimmed = value.strip()
    if not trimmed:
        return True
    lowered = trimmed.lower()
    if lowered in FORBIDDEN_EXACT:
        return True
    return any(lowered.startswith(prefix) for prefix in FORBIDDEN_PREFIXES)


def is_forbidden_value(value: str | None) -> bool:
    """Like is_placeholder, but an empty value is acceptable (it just disables a feature)."""
    if not value or not value.strip():
        return False
    lowered = value.strip().lower()
    if lowered in FORBIDDEN_EXACT:
        return True
    return any(lowered.startswith(prefix) for prefix in FORBIDDEN_PREFIXES)


def cloudflare_api(
    token: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
) -> object:
    """Make one Cloudflare API request without exposing response bodies or credentials."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(
        f"https://api.cloudflare.com/client/v4{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "security-camera-provisioner/1.0",
        },
        method=method,
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"Cloudflare API request failed with HTTP {exc.code}") from None
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Cloudflare API request failed") from None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError("Cloudflare API rejected the request")
    return payload.get("result")


def worker_provision_request(
    worker_url: str,
    secret: str,
    payload: dict[str, object],
) -> None:
    """Send technician-only tenant data to the Worker without logging request contents."""
    request = Request(
        f"{worker_url.rstrip('/')}/api/internal/provision/tenant",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Internal-Secret": secret,
            "User-Agent": "security-camera-provisioner/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            if response.status != 200:
                raise RuntimeError(f"Worker tenant provisioning failed with HTTP {response.status}")
    except HTTPError as exc:
        raise RuntimeError(f"Worker tenant provisioning failed with HTTP {exc.code}") from None
    except (URLError, TimeoutError) as exc:
        raise RuntimeError("Worker tenant provisioning request failed") from None


# ---------------------------------------------------------------------------------------------
# .env editing that preserves comments, ordering and unrelated lines
# ---------------------------------------------------------------------------------------------


class EnvFile:
    """Line-oriented .env editor: never reorders or rewrites lines it does not own."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.existed = path.exists()
        self.lines: list[str] = (
            path.read_text(encoding="utf-8").splitlines() if self.existed else []
        )
        self._last_section: str | None = None

    # -- reads -------------------------------------------------------------------------------
    def get(self, key: str) -> str | None:
        # Last occurrence wins, which is how Docker Compose and dotenv read a duplicated key.
        found: str | None = None
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match and match.group(1) == key:
                found = parse_value(match.group(2))
        return found

    def has(self, key: str) -> bool:
        return any(
            (match := ENV_LINE_RE.match(line)) is not None and match.group(1) == key
            for line in self.lines
        )

    def items(self) -> list[tuple[str, str]]:
        """Effective KEY/VALUE pairs, one per key (see `get`)."""
        pairs: dict[str, str] = {}
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match:
                pairs[match.group(1)] = parse_value(match.group(2))
        return list(pairs.items())

    def duplicate_keys(self) -> list[str]:
        seen: dict[str, int] = {}
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match:
                seen[match.group(1)] = seen.get(match.group(1), 0) + 1
        return sorted(key for key, count in seen.items() if count > 1)

    # -- writes ------------------------------------------------------------------------------
    def set(self, key: str, value: str, *, section: str | None = None) -> None:
        rendered = f"{key}={format_value(value)}"
        first: int | None = None
        kept: list[str] = []
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match and match.group(1) == key:
                if first is not None:
                    continue  # a later duplicate would win for Compose; drop it
                first = len(kept)
                # Leave the line byte-identical when the value already matches, so re-running
                # against a hand-written .env produces no cosmetic quoting churn.
                if parse_value(match.group(2)) != value:
                    line = rendered
            kept.append(line)
        if first is not None:
            self.lines = kept
            if section:
                self._last_section = section
            return

        if section and section != self._last_section:
            if self.lines and self.lines[-1].strip():
                self.lines.append("")
            self.lines.extend(section.splitlines())
        self._last_section = section
        self.lines.append(rendered)

    def remove(self, key: str) -> bool:
        """Drop every definition of `key`; True when at least one line was removed."""
        kept: list[str] = []
        removed = False
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match and match.group(1) == key:
                removed = True
                continue
            kept.append(line)
        self.lines = kept
        return removed

    def remove_key_prefixes(self, prefixes: tuple[str, ...]) -> list[str]:
        removed: list[str] = []
        kept: list[str] = []
        for line in self.lines:
            match = ENV_LINE_RE.match(line)
            if match and any(match.group(1).startswith(p) for p in prefixes):
                removed.append(match.group(1))
                continue
            kept.append(line)
        self.lines = kept
        return removed

    def to_text(self) -> str:
        return "\n".join(self.lines).rstrip("\n") + "\n"


def write_secret_file(path: Path, text: str, mode: int = 0o600) -> None:
    """Atomically write a secret-bearing file with restrictive permissions.

    Only directories this script creates are tightened: changing the mode of an existing
    directory (the repository root, `frontend/`, `external-auth-service/`) would be an
    unrelated, surprising modification of the operator's working tree.
    """
    parent_existed = path.parent.is_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        with contextlib.suppress(OSError):
            path.parent.chmod(0o700)
    if not text.endswith("\n"):
        text += "\n"

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


# ---------------------------------------------------------------------------------------------
# Derivations
# ---------------------------------------------------------------------------------------------

def strip_template_preamble(text: str) -> str:
    """Drop the example file's "copy me into include/" instructions from a generated config."""
    lines = text.splitlines(keepends=True)
    if lines and "Copy to include/config.h" in lines[0]:
        while lines and lines[0].lstrip().startswith("//"):
            lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    return "".join(lines)


def c_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def find_define(text: str, name: str) -> str | None:
    match = re.search(rf'(?m)^[ \t]*#define[ \t]+{re.escape(name)}[ \t]+"([^"\n]*)"', text)
    return match.group(1) if match else None


def replace_define(text: str, name: str, rendered: str) -> str:
    pattern = re.compile(rf"(?m)^([ \t]*#define[ \t]+{re.escape(name)}[ \t]+)(.*)$")
    new_text, count = pattern.subn(lambda m: m.group(1) + rendered, text, count=1)
    if count:
        return new_text
    return text.rstrip("\n") + f"\n#define {name} {rendered}\n"


# ---------------------------------------------------------------------------------------------
# Provisioner
# ---------------------------------------------------------------------------------------------


@dataclass
class Options:
    root: Path
    systems: list[str]
    rotate: bool
    interactive: bool
    lan_host: str | None
    wifi_ssid: str | None
    wifi_password: str | None
    provision: bool = False


@dataclass
class Report:
    files: list[Path] = field(default_factory=list)
    created: list[tuple[str, str]] = field(default_factory=list)
    rotated: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class Provisioner:
    def __init__(self, options: Options) -> None:
        self.o = options
        self.root = options.root
        self.report = Report()

        self.root_env = EnvFile(self.root / ".env")
        self.frontend_env = EnvFile(self.root / "frontend" / ".env.local")
        self.root_system_before_provision = self.root_env.get("SYSTEM_ID") or self.root_env.get(
            "PiAuth__DefaultSystemId"
        )
        self.root_tunnel_id_before_provision = self.root_env.get("CLOUDFLARE_TUNNEL_ID") or ""
        self.root_tunnel_token_before_provision = (
            self.root_env.get("CLOUDFLARE_TUNNEL_TOKEN") or ""
        )
        self.technician_env: EnvFile | None = None
        self.dist_dir = self.root / "dist" / "devices"
        self.pi_envs = {
            system: EnvFile(self.dist_dir / system / "pi.env") for system in options.systems
        }
        # Systems whose config.h is still the untouched example (its values are placeholders).
        self.from_template: set[str] = set()
        self.config_headers: dict[str, str] = {}
        for system in options.systems:
            if not (self.dist_dir / system / "config.h").exists():
                self.from_template.add(system)
            self.config_headers[system] = self._read_header(system)

        # `frontend/.env` is the older single-dotenv file. Next.js gives `.env.local`
        # precedence, so its session secret and external-auth URL are adopted rather than
        # silently replaced by fresh values.
        legacy_frontend = self.root / "frontend" / ".env"
        self.legacy_frontend_env = EnvFile(legacy_frontend) if legacy_frontend.exists() else None

        self._lan_cache: str | None = None
        # True when the operator supplied the address (--lan-host or a prompt answer), so the
        # value must win over whatever an older pi.env already contains.
        self._lan_explicit = False
        self._wifi_cache: tuple[str, str] | None = None

    # -- io ----------------------------------------------------------------------------------
    def _read_header(self, system: str) -> str:
        path = self.dist_dir / system / "config.h"
        if path.exists():
            return path.read_text(encoding="utf-8")
        template = self.root / "esp32-alert-terminal" / "include" / "config.example.h"
        if not template.exists():
            die(f"missing ESP32 config template: {self.rel(template)}")
        return strip_template_preamble(template.read_text(encoding="utf-8"))

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def remember(self, path: Path) -> None:
        if path not in self.report.files:
            self.report.files.append(path)

    # -- prompting ---------------------------------------------------------------------------
    def ask(self, label: str, default: str = "", *, secret: bool = False) -> str:
        """Ask for an external value; an empty answer keeps `default`."""
        if not self.o.interactive:
            return default

        if default:
            shown = "***" if secret else default
        else:
            shown = "empty = disabled"
        prompt = f"  {label} [{shown}]: "
        try:
            answer = getpass.getpass(prompt) if secret else input(prompt)
        except EOFError:
            print()
            die(
                f"no answer for {label!r} (stdin closed); set it beforehand or re-run "
                "with --non-interactive"
            )
        except KeyboardInterrupt:
            print()
            die("interrupted")
        answer = (answer or "").strip()
        return answer or default

    def external(
        self,
        env: EnvFile,
        key: str,
        prompt: str,
        default: str = "",
        *,
        secret: bool = False,
        placeholder=is_placeholder,
    ) -> str:
        """Resolve a value that cannot be generated.

        Order: the value already in the file, then the process environment, then a prompt whose default is
        `default`.

        An explicitly empty value in the file is preserved so an operator can deliberately disable
        an optional feature rather than silently enabling it.
        """
        existing = env.get(key)
        if existing is not None:
            if not placeholder(existing):
                return existing
            if not existing.strip():
                return ""
        from_process = os.environ.get(key, "").strip()
        if from_process and not placeholder(from_process):
            return from_process
        answer = self.ask(prompt, default, secret=secret)
        return answer if not placeholder(answer) else ""

    # -- orchestration -----------------------------------------------------------------------
    def run(self) -> None:
        self.provision_root_env()
        self.provision_frontend_env()
        for system in self.o.systems:
            self.provision_pi_env(system)
            self.provision_config_header(system)
        if self.o.provision:
            self.provision_remote(self.o.systems[0])

    def write_all(self) -> None:
        for env in (
            self.root_env,
            self.frontend_env,
            *self.pi_envs.values(),
            *([self.technician_env] if self.technician_env is not None else []),
        ):
            write_secret_file(env.path, env.to_text())
            self.remember(env.path)
        for system, text in self.config_headers.items():
            path = self.dist_dir / system / "config.h"
            write_secret_file(path, text)
            self.remember(path)

    # -- generated-vs-preserved bookkeeping --------------------------------------------------
    def secret(self, env: EnvFile, key: str, generator) -> str:
        existing = env.get(key)
        if not self.o.rotate and existing and not is_placeholder(existing):
            return existing
        value = generator()
        rotated = self.o.rotate and bool(existing) and not is_placeholder(existing)
        (self.report.rotated if rotated else self.report.created).append(
            (self.rel(env.path), key)
        )
        return value

    @staticmethod
    def required_environment(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            die(f"{name} must be set in the technician's environment")
        return value

    def persist_technician_env(self) -> None:
        if self.technician_env is None:
            return
        write_secret_file(self.technician_env.path, self.technician_env.to_text())
        self.remember(self.technician_env.path)

    def persist_frontend_env(self) -> None:
        write_secret_file(self.frontend_env.path, self.frontend_env.to_text())
        self.remember(self.frontend_env.path)

    def assert_tunnel_id_is_unclaimed(self, system: str, tunnel_id: str) -> None:
        state_dir = self.root / "dist" / "provisioning"
        if not state_dir.exists():
            return
        for state_path in state_dir.glob("*/technician.env"):
            owner = state_path.parent.name
            if owner == system:
                continue
            recorded_id = EnvFile(state_path).get("CLOUDFLARE_TUNNEL_ID")
            if recorded_id == tunnel_id:
                raise RuntimeError(
                    f"Cloudflare tunnel {tunnel_id} is already recorded for {owner}; "
                    f"refusing to configure it for {system}"
                )

    def resolve_shared_bff_access_token(self, api_token: str, account_id: str) -> str:
        shared_name = "security-camera-bff"
        credential_sources: list[dict[str, str]] = []
        process_values = {
            key: os.environ.get(key, "").strip()
            for key in (
                "CF_ACCESS_SERVICE_TOKEN_ID",
                "CF_ACCESS_CLIENT_ID",
                "CF_ACCESS_CLIENT_SECRET",
            )
        }
        frontend_values = {
            key: self.frontend_env.get(key) or ""
            for key in (
                "CF_ACCESS_SERVICE_TOKEN_ID",
                "CF_ACCESS_CLIENT_ID",
                "CF_ACCESS_CLIENT_SECRET",
            )
        }
        merged_values = {
            key: process_values[key] or frontend_values[key]
            for key in process_values
        }
        credential_sources.append(merged_values)
        credential_sources.extend((process_values, frontend_values))

        state_dir = self.root / "dist" / "provisioning"
        if state_dir.exists():
            for state_path in sorted(state_dir.glob("*/technician.env")):
                state = EnvFile(state_path)
                credential_sources.append({
                    key: state.get(key) or ""
                    for key in (
                        "CF_ACCESS_SERVICE_TOKEN_ID",
                        "CF_ACCESS_CLIENT_ID",
                        "CF_ACCESS_CLIENT_SECRET",
                    )
                })

        tokens = self.cloudflare_result_list(
            cloudflare_api(
                api_token,
                "GET",
                f"/accounts/{account_id}/access/service_tokens?name={shared_name}",
            ),
            "service-token lookup",
        )
        shared_tokens = [token for token in tokens if token.get("name") == shared_name]
        if len(shared_tokens) > 1:
            raise RuntimeError(
                "Multiple Cloudflare Access service tokens are named security-camera-bff; "
                "resolve the duplicate before provisioning"
            )

        if shared_tokens:
            token = shared_tokens[0]
            token_id = str(token.get("id") or "")
            client_id = str(token.get("client_id") or "")
            for source in credential_sources:
                source_id = source.get("CF_ACCESS_SERVICE_TOKEN_ID", "")
                source_client_id = source.get("CF_ACCESS_CLIENT_ID", "")
                client_secret = source.get("CF_ACCESS_CLIENT_SECRET", "")
                if (
                    source_client_id
                    and client_secret
                    and (not source_id or source_id == token_id)
                    and (not client_id or source_client_id == client_id)
                ):
                    break
            else:
                raise RuntimeError(
                    "The shared Cloudflare Access token exists, but its client credentials "
                    "are unavailable or do not match. Set CF_ACCESS_CLIENT_ID and "
                    "CF_ACCESS_CLIENT_SECRET for security-camera-bff."
                )
        else:
            token = self.cloudflare_result_object(
                cloudflare_api(
                    api_token,
                    "POST",
                    f"/accounts/{account_id}/access/service_tokens",
                    {"name": shared_name, "duration": "8760h"},
                ),
                "shared service-token creation",
            )
            token_id = str(token.get("id") or "")
            client_id = str(token.get("client_id") or "")
            client_secret = str(token.get("client_secret") or "")
            if token.get("name") != shared_name or not (
                token_id and client_id and client_secret
            ):
                raise RuntimeError("Cloudflare shared service-token response was incomplete")

        if not token_id or not client_id or not client_secret:
            raise RuntimeError("Cloudflare shared service-token credentials are incomplete")

        self.frontend_env.set("CF_ACCESS_SERVICE_TOKEN_ID", token_id)
        self.frontend_env.set("CF_ACCESS_CLIENT_ID", client_id)
        self.frontend_env.set("CF_ACCESS_CLIENT_SECRET", client_secret)
        self.persist_frontend_env()
        return token_id

    @staticmethod
    def cloudflare_result_object(result: object, action: str) -> dict[str, object]:
        if not isinstance(result, dict):
            raise RuntimeError(f"Cloudflare {action} returned an invalid response")
        return result

    @staticmethod
    def cloudflare_result_list(result: object, action: str) -> list[dict[str, object]]:
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise RuntimeError(f"Cloudflare {action} returned an invalid response")
        return result

    def provision_remote(self, system: str) -> None:
        """Create per-site Cloudflare ingress and register its public tenant endpoints."""
        api_token = self.required_environment("CLOUDFLARE_API_TOKEN")
        account_id = self.required_environment("CLOUDFLARE_ACCOUNT_ID")
        zone_id = self.required_environment("CLOUDFLARE_ZONE_ID")
        domain = self.required_environment("PUBLIC_DOMAIN").strip(".").lower()
        provisioning_secret = self.required_environment("PROVISIONING_API_SECRET")
        read_secret = self.required_environment("TENANT_CONFIG_READ_SECRET")
        worker_url = self.root_env.get("EXTERNAL_AUTH_URL") or ""
        try:
            worker_parts = urlsplit(worker_url)
        except ValueError:
            die("EXTERNAL_AUTH_URL must be the deployed HTTPS external-auth Worker URL")
        if (
            worker_parts.scheme != "https"
            or not worker_parts.hostname
            or worker_parts.hostname.lower() == "localhost"
            or worker_parts.username is not None
            or worker_parts.password is not None
            or "example.workers.dev" in worker_url
            or worker_parts.path not in ("", "/")
        ):
            die("EXTERNAL_AUTH_URL must be the deployed HTTPS external-auth Worker URL")
        labels = domain.split(".")
        if (
            len(labels) < 2
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in labels
            )
        ):
            die("PUBLIC_DOMAIN must be a DNS domain name without a wildcard or URL scheme")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", account_id) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", zone_id
        ):
            die("CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_ZONE_ID must be API identifiers")

        technician_path = self.root / "dist" / "provisioning" / system / "technician.env"
        self.technician_env = EnvFile(technician_path)
        tech = self.technician_env
        admin_username = f"cam_admin_{system}"
        admin_password = self.secret(tech, "FACTORY_ADMIN_PASSWORD", new_secret)
        tech.set("FACTORY_ADMIN_USERNAME", admin_username)
        tech.set("FACTORY_ADMIN_PASSWORD", admin_password)
        tech.set("SYSTEM_ID", system)
        self.persist_technician_env()

        api_host = f"{system}-api.{domain}"
        camera_host = f"{system}-cam.{domain}"
        mqtt_host = f"{system}-mqtt.{domain}"
        hostnames = {
            "backendUrl": f"https://{api_host}",
            "mediamtxUrl": f"https://{camera_host}",
            "mqttWsUrl": f"wss://{mqtt_host}/mqtt",
        }

        tunnels = self.cloudflare_result_list(
            cloudflare_api(
                api_token,
                "GET",
                f"/accounts/{account_id}/cfd_tunnel?name={system}",
            ),
            "tunnel lookup",
        )
        matching_tunnels = [item for item in tunnels if item.get("name") == system]
        if len(matching_tunnels) > 1:
            raise RuntimeError(
                f"Cloudflare returned multiple tunnels named {system}; "
                "resolve the duplicate before provisioning"
            )
        tunnel = matching_tunnels[0] if matching_tunnels else None
        if tunnel is None:
            if tunnels:
                returned_names = sorted(str(item.get("name") or "<unnamed>") for item in tunnels)
                raise RuntimeError(
                    f"Cloudflare tunnel lookup for {system} returned non-matching tunnels "
                    f"({', '.join(returned_names)}); refusing to use or modify them"
                )
            if tech.get("CLOUDFLARE_TUNNEL_ID"):
                raise RuntimeError(
                    f"Tunnel state for {system} records an existing tunnel, but Cloudflare "
                    "did not return a tunnel with that exact name; refusing to create or "
                    "modify another tunnel"
                )
            result = cloudflare_api(
                api_token,
                "POST",
                f"/accounts/{account_id}/cfd_tunnel",
                {"name": system, "config_src": "cloudflare"},
            )
            tunnel = self.cloudflare_result_object(result, "tunnel creation")
        if tunnel.get("name") != system:
            raise RuntimeError(
                f"Cloudflare returned tunnel {tunnel.get('name')!r} while provisioning "
                f"{system}; refusing to modify it"
            )
        tunnel_id = str(tunnel.get("id") or "")
        if not tunnel_id or not re.fullmatch(r"[A-Za-z0-9_-]+", tunnel_id):
            raise RuntimeError("Cloudflare tunnel lookup or creation returned no tunnel id")
        recorded_tunnel_id = tech.get("CLOUDFLARE_TUNNEL_ID") or ""
        if recorded_tunnel_id and recorded_tunnel_id != tunnel_id:
            raise RuntimeError(
                f"Cloudflare tunnel {system} has ID {tunnel_id}, but its saved state records "
                f"{recorded_tunnel_id}; refusing to modify it"
            )
        self.assert_tunnel_id_is_unclaimed(system, tunnel_id)

        ingress = [
            {"hostname": api_host, "service": DEFAULT_TUNNEL_API_SERVICE},
            {"hostname": camera_host, "service": DEFAULT_TUNNEL_CAMERA_SERVICE},
            {"hostname": mqtt_host, "service": DEFAULT_TUNNEL_MQTT_SERVICE},
            {"service": "http_status:404"},
        ]
        tunnel_token = tech.get("CLOUDFLARE_TUNNEL_TOKEN") or ""
        if not tunnel_token:
            tunnel_token_result = cloudflare_api(
                api_token,
                "GET",
                f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token",
            )
            if not isinstance(tunnel_token_result, str) or not tunnel_token_result:
                raise RuntimeError("Cloudflare tunnel token response was empty or invalid")
            tunnel_token = tunnel_token_result
        tech.set("CLOUDFLARE_TUNNEL_ID", tunnel_id)
        tech.set("CLOUDFLARE_TUNNEL_TOKEN", tunnel_token)
        self.persist_technician_env()

        access_token_id = self.resolve_shared_bff_access_token(api_token, account_id)

        cloudflare_api(
            api_token,
            "PUT",
            f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
            {"config": {"ingress": ingress}},
        )

        for hostname in (api_host, camera_host, mqtt_host):
            query_name = hostname.replace(".", "%2E")
            records = self.cloudflare_result_list(
                cloudflare_api(
                    api_token,
                    "GET",
                    f"/zones/{zone_id}/dns_records?type=CNAME&name={query_name}",
                ),
                "DNS lookup",
            )
            dns_record = {
                "type": "CNAME",
                "name": hostname,
                "content": f"{tunnel_id}.cfargotunnel.com",
                "proxied": True,
                "ttl": 1,
            }
            if records:
                record_id = str(records[0].get("id") or "")
                if not record_id or not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
                    raise RuntimeError("Cloudflare DNS lookup returned a record without an id")
                cloudflare_api(
                    api_token,
                    "PUT",
                    f"/zones/{zone_id}/dns_records/{record_id}",
                    dns_record,
                )
            else:
                cloudflare_api(api_token, "POST", f"/zones/{zone_id}/dns_records", dns_record)

        apps = self.cloudflare_result_list(
            cloudflare_api(
                api_token,
                "GET",
                f"/accounts/{account_id}/access/apps?domain={api_host.replace('.', '%2E')}",
            ),
            "Access application lookup",
        )
        app = next((item for item in apps if item.get("domain") == api_host), None)
        if app is None:
            app = self.cloudflare_result_object(
                cloudflare_api(
                    api_token,
                    "POST",
                    f"/accounts/{account_id}/access/apps",
                    {
                        "name": f"Security Camera API {system}",
                        "domain": api_host,
                        "type": "self_hosted",
                        "session_duration": "24h",
                    },
                ),
                "Access application creation",
            )
        app_id = str(app.get("id") or "")
        if not app_id or not re.fullmatch(r"[A-Za-z0-9_-]+", app_id):
            raise RuntimeError("Cloudflare Access application response had no id")
        policies = self.cloudflare_result_list(
            cloudflare_api(
                api_token,
                "GET",
                f"/accounts/{account_id}/access/apps/{app_id}/policies",
            ),
            "Access policy lookup",
        )
        service_token_policy = next(
            (
                policy
                for policy in policies
                if any(
                    isinstance(item, dict)
                    and (
                        item.get("service_token") == access_token_id
                        or (
                            isinstance(item.get("service_token"), dict)
                            and access_token_id
                            in (
                                item["service_token"].get("token_id"),
                                item["service_token"].get("id"),
                            )
                        )
                    )
                    for item in (policy.get("include") or [])
                )
            ),
            None,
        )
        policy_payload: dict[str, object] = {
            "name": f"Vercel BFF {system}",
            "decision": "non_identity",
            "precedence": 1,
            "include": [{"service_token": {"token_id": access_token_id}}],
        }
        if service_token_policy is None:
            cloudflare_api(
                api_token,
                "POST",
                f"/accounts/{account_id}/access/apps/{app_id}/policies",
                policy_payload,
            )
        elif (
            service_token_policy.get("decision") != "non_identity"
            or service_token_policy.get("precedence") != 1
            or service_token_policy.get("include") != policy_payload["include"]
        ):
            policy_id = str(service_token_policy.get("id") or "")
            if not policy_id or not re.fullmatch(r"[A-Za-z0-9_-]+", policy_id):
                raise RuntimeError("Cloudflare Access policy lookup returned no policy id")
            cloudflare_api(
                api_token,
                "PUT",
                f"/accounts/{account_id}/access/apps/{app_id}/policies/{policy_id}",
                policy_payload,
            )

        root_tunnel_belongs_to_system = (
            self.root_system_before_provision == system
            or (
                self.root_system_before_provision is None
                and (
                    not self.root_tunnel_id_before_provision
                    or self.root_tunnel_id_before_provision == tunnel_id
                )
                and (
                    not self.root_tunnel_token_before_provision
                    or self.root_tunnel_id_before_provision == tunnel_id
                )
            )
        )
        if root_tunnel_belongs_to_system:
            self.root_env.set("CLOUDFLARE_TUNNEL_ID", tunnel_id)
            self.root_env.set("CLOUDFLARE_TUNNEL_TOKEN", tunnel_token)
        self.frontend_env.set("TENANT_CONFIG_READ_SECRET", read_secret)

        pi_api_key = self.pi_key(system)
        mqtt_username = self.root_env.get("MQTT_CLIENT_USER") or DEFAULT_MQTT_CLIENT_USER
        mqtt_password = self.root_env.get("MQTT_CLIENT_PASS") or ""
        provision_payload: dict[str, object] = {
            "systemId": system,
            "adminUsername": admin_username,
            "adminPassword": admin_password,
            "piApiKey": pi_api_key,
            **hostnames,
            "mqttUsername": mqtt_username,
            "mqttPassword": mqtt_password,
        }
        worker_provision_request(worker_url, provisioning_secret, provision_payload)
        self.report.notes.append(
            f"Cloudflare tunnel and Access are configured for {system}; technician credentials "
            f"are in {self.rel(technician_path)}."
        )

    @staticmethod
    def plain(env: EnvFile, key: str, default: str) -> str:
        existing = env.get(key)
        if existing is not None and not is_placeholder(existing):
            return existing
        if existing is not None and not existing.strip():
            return ""  # an explicit empty value is a deliberate "disabled"
        return default

    # ---- root .env -------------------------------------------------------------------------
    def provision_root_env(self) -> None:
        env = self.root_env
        system = self.o.systems[0]
        section_db = (
            "# --- Local edge PostgreSQL ------------------------------------------------------\n"
            "# Neon is used only by the cloud external-auth Worker; never store its credentials here."
        )
        section_auth = (
            "# --- Per-site backend identity --------------------------------------------------\n"
            "# This installation serves one systemId; use a separate stack for every customer."
        )

        env.set("SYSTEM_ID", system, section=section_auth)
        postgres_password = self.secret(env, "POSTGRES_PASSWORD", new_secret)
        env.set("POSTGRES_PASSWORD", postgres_password, section=section_db)
        db_url = (
            "Host=postgres;Port=5432;Database=security_camera;Username=security_camera;"
            f"Password={postgres_password};SSL Mode=Disable"
        )
        env.set("DB_URL", db_url)

        env.set("Jwt__Secret", self.secret(env, "Jwt__Secret", new_secret), section=section_auth)
        env.set("Jwt__ExpirationMinutes", self.plain(env, "Jwt__ExpirationMinutes", "30"))
        if env.has("Admin__DeviceCode") and not is_placeholder(env.get("Admin__DeviceCode")):
            env.set("Admin__DeviceCode", env.get("Admin__DeviceCode") or "")
        else:
            env.set("Admin__DeviceCode", self.secret(env, "Admin__DeviceCode", new_device_code))

        env.set("PiAuth__ApiKey", self.secret(env, "PiAuth__ApiKey", new_pi_key))
        env.set("PiAuth__DefaultSystemId", system)
        env.set("PiAuth__NodeSystemId", system)
        for additional_system in self.o.systems[1:]:
            env.set(
                f"PiAuth__Systems__{additional_system}",
                self.secret(
                    env,
                    f"PiAuth__Systems__{additional_system}",
                    new_pi_key,
                ),
            )
            terminal_secret_key = (
                f"PiAuth__AlertTerminalSystems__{additional_system}"
            )
            env.set(
                terminal_secret_key,
                self.secret(env, terminal_secret_key, new_terminal_key),
            )
        terminal_key = env.get(f"PiAuth__AlertTerminalSystems__{system}")
        if not terminal_key or is_placeholder(terminal_key):
            terminal_key = self.secret(env, "ALERT_TERMINAL_API_KEY", new_terminal_key)
        env.set("ALERT_TERMINAL_API_KEY", terminal_key)
        env.set(f"PiAuth__AlertTerminalSystems__{system}", terminal_key)

        if self.o.provision:
            internal = os.environ.get("INTERNAL_API_SECRET", "").strip() or env.get(
                "INTERNAL_API_SECRET"
            )
        else:
            internal = env.get("INTERNAL_API_SECRET") or os.environ.get(
                "INTERNAL_API_SECRET", ""
            ).strip()
        if not internal:
            if self.o.provision:
                die("INTERNAL_API_SECRET must be supplied by the Worker deployment for --provision")
            internal = self.secret(env, "INTERNAL_API_SECRET", new_secret)
        env.set("INTERNAL_API_SECRET", internal, section=section_auth)
        env.set("ExternalAuth__InternalSecret", internal)
        env.set("ExternalAuth__UseStub", "false")
        external_auth_url = self.external(
            env,
            "EXTERNAL_AUTH_URL",
            "EXTERNAL_AUTH_URL (deployed external-auth Worker URL)",
            DEFAULT_LOCAL_EXTERNAL_AUTH,
        )
        env.set("EXTERNAL_AUTH_URL", external_auth_url)
        env.set("ExternalAuth__BaseUrl", external_auth_url)

        env.set(
            "BFF_SESSION_SECRET",
            self.secret(env, "BFF_SESSION_SECRET", self.bff_secret_fallback),
            section="# --- BFF/session configuration ------------------------------------------------",
        )

        backend_user = self.plain(env, "MQTT_BACKEND_USER", DEFAULT_MQTT_BACKEND_USER)
        client_user = self.plain(env, "MQTT_CLIENT_USER", DEFAULT_MQTT_CLIENT_USER)
        env.set("MQTT_BACKEND_USER", backend_user)
        env.set("MQTT_BACKEND_PASS", self.secret(env, "MQTT_BACKEND_PASS", new_secret))
        env.set("MQTT_CLIENT_USER", client_user)
        client_pass = self.secret(env, "MQTT_CLIENT_PASS", new_secret)
        env.set("MQTT_CLIENT_PASS", client_pass)
        env.set("Mqtt__Enabled", self.plain(env, "Mqtt__Enabled", "true"))
        env.set("Mqtt__TopicPrefix", self.plain(env, "Mqtt__TopicPrefix", "systems"))

        lan_host = self.lan_host()
        env.set("EDGE_LAN_BIND", self.plain(env, "EDGE_LAN_BIND", lan_host))
        env.set(
            "DASHBOARD_PUBLIC_URL",
            self.external(env, "DASHBOARD_PUBLIC_URL", "DASHBOARD_PUBLIC_URL (Vercel dashboard URL)"),
        )
        env.set("CLOUDFLARE_TUNNEL_TOKEN", self.plain(env, "CLOUDFLARE_TUNNEL_TOKEN", ""))
        env.set("CLOUDFLARE_TUNNEL_ID", self.plain(env, "CLOUDFLARE_TUNNEL_ID", ""))
        env.set("ALLOWED_ORIGINS", self.plain(env, "ALLOWED_ORIGINS", ""))
        env.set("COOKIE_SECURE", self.plain(env, "COOKIE_SECURE", "true"))
        env.set("TRUST_PROXY_HEADERS", self.plain(env, "TRUST_PROXY_HEADERS", "true"))
        env.set("Cors__AllowedOrigins", self.plain(env, "Cors__AllowedOrigins", ""))

        # Scrub anything that trips ProductionSecretValidator.
        removed = env.remove_key_prefixes(FORBIDDEN_KEY_PREFIXES)
        if removed:
            self.report.notes.append(
                "removed stub-account keys from .env (they make the backend refuse to start): "
                + ", ".join(removed)
            )

        self.warn_about_dev_looking_secrets()


    def warn_about_dev_looking_secrets(self) -> None:
        """Flag preserved values that are not repo placeholders but still look like dev keys.

        `ProductionSecretValidator` accepts these, so they are kept (they may be the keys the
        running deployment already uses), but an operator probably wants them rotated before
        trusting the stack with a real camera.
        """
        suspects: list[str] = []
        for env in (self.root_env,):
            for key, value in env.items():
                if not value or is_placeholder(value):
                    continue
                if value.startswith("sk_dev_") or value.lower().startswith("dev-"):
                    suspects.append(f"{self.rel(env.path)}: {key}")
        if suspects:
            self.report.notes.append(
                "preserved values that look like development keys (pass --rotate to replace "
                "them): " + ", ".join(suspects)
            )

    def default_system(self) -> str:
        """The single system served by this edge Compose installation."""
        value = self.root_env.get("PiAuth__DefaultSystemId")
        if value and not is_placeholder(value):
            return value
        return self.o.systems[0]

    def pi_key(self, system: str) -> str:
        if system == self.default_system():
            return self.root_env.get("PiAuth__ApiKey") or ""
        return self.root_env.get(f"PiAuth__Systems__{system}") or ""

    # ---- frontend/.env.local ----------------------------------------------------------------
    def provision_frontend_env(self) -> None:
        env = self.frontend_env
        root = self.root_env
        # These values configure a local BFF only; Vercel has its own deployment environment.
        env.set("BFF_SESSION_SECRET", root.get("BFF_SESSION_SECRET") or "")
        env.set("INTERNAL_API_SECRET", root.get("INTERNAL_API_SECRET") or "")
        env.set(
            "EXTERNAL_AUTH_URL",
            root.get("EXTERNAL_AUTH_URL") or self.external_auth_url(),
        )
        env.set(
            "TENANT_CONFIG_READ_SECRET",
            self.external(env, "TENANT_CONFIG_READ_SECRET", "TENANT_CONFIG_READ_SECRET"),
        )
        env.set("CF_ACCESS_CLIENT_ID", self.plain(env, "CF_ACCESS_CLIENT_ID", ""))
        env.set("CF_ACCESS_CLIENT_SECRET", self.plain(env, "CF_ACCESS_CLIENT_SECRET", ""))
        env.set("TRUST_PROXY_HEADERS", self.plain(env, "TRUST_PROXY_HEADERS", "true"))
        # The legacy frontend/.env is only noted, never deleted.
        if self.legacy_frontend_env is not None:
            self.report.notes.append(
                f"{self.rel(self.legacy_frontend_env.path)} is still present and Next.js now "
                "prefers .env.local; delete it once the generated values look right."
            )
        env.set("COOKIE_SECURE", self.plain(env, "COOKIE_SECURE", "false"))

    def bff_secret_fallback(self) -> str:
        """Reuse the legacy frontend/.env session secret when it is usable."""
        if self.legacy_frontend_env is not None:
            legacy = self.legacy_frontend_env.get("BFF_SESSION_SECRET")
            if legacy and not is_placeholder(legacy) and len(legacy.encode("utf-8")) >= 32:
                return legacy
        return new_secret()

    def external_auth_url(self) -> str:
        """Server-side external-auth target for local `next dev`."""
        if self.legacy_frontend_env is not None:
            legacy = self.legacy_frontend_env.get("EXTERNAL_AUTH_URL")
            if legacy and not is_placeholder(legacy):
                return legacy
        value = self.root_env.get("EXTERNAL_AUTH_URL")
        if value and not is_placeholder(value):
            return value
        return DEFAULT_LOCAL_EXTERNAL_AUTH

    # ---- dist/devices/<id>/pi.env -----------------------------------------------------------
    def lan_host(self) -> str:
        if self._lan_cache:
            return self._lan_cache
        if self.o.lan_host:
            self._lan_cache = self.o.lan_host
            self._lan_explicit = True
            return self._lan_cache

        # Reuse whatever the operator already set for RTSP ingest or the ESP32 broker. Values are
        # only trusted from files that were already generated: the example config.h ships
        # `192.168.1.10`, which would otherwise be adopted as a real address.
        for system in self.o.systems:
            existing = self.pi_envs[system].get("RTSP_HOST")
            if existing and not is_placeholder(existing):
                self._lan_cache = existing
                return existing
            if system in self.from_template:
                continue
            defined = find_define(self.config_headers.get(system, ""), "MQTT_HOST")
            if defined and not is_placeholder(defined):
                self._lan_cache = defined
                return defined

        answer = self.ask(
            "LAN address of this machine (Pi RTSP ingest + ESP32 MQTT broker)",
            DEFAULT_LAN_HOST,
        )
        self._lan_cache = answer or DEFAULT_LAN_HOST
        # An answer that differs from what the file already holds is a correction, not a default.
        self._lan_explicit = bool(answer) and answer != DEFAULT_LAN_HOST
        return self._lan_cache

    def wifi(self) -> tuple[str, str]:
        if self._wifi_cache:
            return self._wifi_cache
        if self.o.wifi_ssid is not None and self.o.wifi_password is not None:
            self._wifi_cache = (self.o.wifi_ssid, self.o.wifi_password)
            return self._wifi_cache

        ssid = password = ""
        for system in self.o.systems:
            if system in self.from_template:
                continue
            text = self.config_headers.get(system, "")
            found_ssid = find_define(text, "WIFI_SSID")
            found_password = find_define(text, "WIFI_PASSWORD")
            if not ssid and found_ssid and not is_placeholder(found_ssid):
                ssid = found_ssid
            if not password and found_password and not is_placeholder(found_password):
                password = found_password
            if ssid and password:
                break

        if not ssid:
            ssid = self.ask("Wi-Fi SSID for the ESP32 terminal(s)", "")
        if not password:
            password = self.ask("Wi-Fi password for the ESP32 terminal(s)", "", secret=True)
        if not ssid or not password:
            warn(
                "Wi-Fi SSID/password are empty; the generated config.h will not connect until "
                "WIFI_SSID and WIFI_PASSWORD are filled in."
            )
        self._wifi_cache = (ssid, password)
        return self._wifi_cache

    def provision_pi_env(self, system: str) -> None:
        env = self.pi_envs[system]
        lan_host = self.lan_host()
        key = self.pi_key(system)

        env.set(
            "BACKEND_HOST",
            lan_host if self._lan_explicit else self.plain(env, "BACKEND_HOST", lan_host),
            section=(
                f"# {GENERATED_MARKER} for {system}. Gitignored, mode 0600.\n"
                "# Install as /etc/security-camera-pi.env (systemd EnvironmentFile)."
            ),
        )
        env.set(
            "BACKEND_URL",
            self.plain(env, "BACKEND_URL", f"http://{lan_host}:{DEFAULT_BACKEND_PORT}"),
        )
        env.set("SYSTEM_ID", system)
        env.set("PI_API_KEY", key)
        env.set("API_KEY", key)
        env.set("STREAM_MODE", self.plain(env, "STREAM_MODE", "webrtc"))
        env.set(
            "RTSP_HOST",
            lan_host if self._lan_explicit else self.plain(env, "RTSP_HOST", lan_host),
            section=(
                "# --- MediaMTX RTSP ingest (host port 8554 in compose.yaml) --------------------\n"
                "# The streamer builds\n"
                "# rtsp://<RTSP_USER>:<API_KEY>@<RTSP_HOST>:<RTSP_PORT>/<SYSTEM_ID>."
            ),
        )
        env.set("RTSP_PORT", self.plain(env, "RTSP_PORT", str(DEFAULT_RTSP_PORT)))
        env.set("RTSP_USER", self.plain(env, "RTSP_USER", "pi"))
        env.set("STREAM_WIDTH", self.plain(env, "STREAM_WIDTH", "1280"))
        env.set("STREAM_HEIGHT", self.plain(env, "STREAM_HEIGHT", "720"))
        env.set("STREAM_FPS", self.plain(env, "STREAM_FPS", "15"))
        env.set("STREAM_BITRATE_KBPS", self.plain(env, "STREAM_BITRATE_KBPS", "2500"))
        env.set("STREAM_FFMPEG_ENCODER", self.plain(env, "STREAM_FFMPEG_ENCODER", "h264_v4l2m2m"))
        env.set("FFMPEG_PATH", self.plain(env, "FFMPEG_PATH", "ffmpeg"))
        env.set(
            "PREVIEW_ENABLED",
            self.plain(env, "PREVIEW_ENABLED", "true"),
            section=(
                "# --- Motion detection / preview / offline queue ---------------------------------"
            ),
        )
        env.set("PREVIEW_INTERVAL", self.plain(env, "PREVIEW_INTERVAL", "1"))
        env.set("MOTION_MIN_AREA", self.plain(env, "MOTION_MIN_AREA", "1500"))
        env.set("COOLDOWN_SECONDS", self.plain(env, "COOLDOWN_SECONDS", "8"))
        env.set("QUEUE_MAX_MB", self.plain(env, "QUEUE_MAX_MB", "500"))

    # ---- dist/devices/<id>/config.h ---------------------------------------------------------
    def provision_config_header(self, system: str) -> None:
        text = self.config_headers[system]
        lan_host = self.lan_host()
        ssid, wifi_password = self.wifi()
        mqtt_user = self.root_env.get("MQTT_CLIENT_USER") or DEFAULT_MQTT_CLIENT_USER

        replacements = [
            ("WIFI_SSID", f'"{c_string(ssid)}"'),
            ("WIFI_PASSWORD", f'"{c_string(wifi_password)}"'),
            ("SYSTEM_ID", f'"{c_string(system)}"'),
            ("MQTT_HOST", f'"{c_string(lan_host)}"'),
            ("MQTT_PORT", "1883"),
            ("MQTT_USE_TLS", "false"),
            ("MQTT_USERNAME", f'"{c_string(mqtt_user)}"'),
            ("MQTT_PASSWORD", f'"{c_string(self.root_env.get("MQTT_CLIENT_PASS") or "")}"'),
            (
                "FALLBACK_STATUS_URL",
                f'"http://{c_string(lan_host)}:{DEFAULT_BACKEND_PORT}/api/device/status"',
            ),
            (
                "FALLBACK_API_KEY",
                f'"{c_string(self.root_env.get(f"PiAuth__AlertTerminalSystems__{system}") or "")}"',
            ),
        ]
        for name, rendered in replacements:
            text = replace_define(text, name, rendered)

        if GENERATED_MARKER not in text.split("\n", 1)[0]:
            text = (
                f"// {GENERATED_MARKER} for system {system} — DO NOT COMMIT.\n"
                "// Source: esp32-alert-terminal/include/config.example.h. Wi-Fi, SYSTEM_ID, MQTT\n"
                "// credentials and the HTTP fallback are managed; pins and tuning stay editable.\n"
                "// Flash with: scripts/init_env.py --flash-esp32 --system "
                f"{system}\n\n" + text
            )
        self.config_headers[system] = text


def note(message: str) -> None:
    print(f"note: {message}")


# ---------------------------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------------------------


def verify_forbidden_values(
    root: Path, env_files: list[EnvFile], headers: dict[str, str]
) -> list[str]:
    """Report every value `ProductionSecretValidator` would refuse to boot with."""
    problems: list[str] = []
    for env in env_files:
        for key, value in env.items():
            if is_forbidden_value(value):
                problems.append(
                    f"{os.path.relpath(env.path, root)}: {key} still holds a development "
                    f"placeholder ('{value}')"
                )
    for system, text in headers.items():
        for name in CONFIG_H_STRING_DEFINES:
            value = find_define(text, name)
            if is_forbidden_value(value):
                problems.append(
                    f"dist/devices/{system}/config.h: {name} still holds a placeholder "
                    f"('{value}')"
                )
    return problems


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
        )
    except (FileNotFoundError, OSError):
        return None


def is_git_repo(root: Path) -> bool:
    result = _git(root, "rev-parse", "--is-inside-work-tree")
    return bool(result and result.returncode == 0 and result.stdout.strip() == "true")


def git_ignores(root: Path, path: Path) -> bool | None:
    """True/False when git can answer, None when git or the repository is unavailable."""
    if not is_git_repo(root):
        return None
    result = _git(root, "check-ignore", "-q", "--no-index", "--", os.path.relpath(path, root))
    return None if result is None else result.returncode == 0


GITIGNORE_BLOCK = (
    "# --- generated by scripts/init_env.py -------------------------------------------------\n"
    "# Per-device provisioning artifacts contain Pi API keys and Wi-Fi passwords.\n"
    "/dist/\n"
)


def ensure_gitignore(root: Path, paths: list[Path], *, fix: bool) -> list[str]:
    """Verify (and with `fix`, repair) that every generated secret file is gitignored."""
    if not is_git_repo(root):
        print("note: not a git repository; .gitignore coverage was not verified")
        return []

    exposed = [p for p in paths if git_ignores(root, p) is False]
    if not exposed:
        return []

    if not fix:
        return [
            f"{os.path.relpath(p, root)} is NOT excluded by .gitignore "
            "(re-run without --check to append /dist/)"
            for p in exposed
        ]

    gitignore = root / ".gitignore"
    text = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if "/dist/" not in text.splitlines():
        if text and not text.endswith("\n"):
            text += "\n"
        gitignore.write_text(
            text + ("\n" if text.strip() else "") + GITIGNORE_BLOCK, encoding="utf-8"
        )
        print(f"updated {os.path.relpath(gitignore, root)}: added /dist/")

    problems: list[str] = []
    for path in exposed:
        if git_ignores(root, path) is not True:
            problems.append(
                f"{os.path.relpath(path, root)} is still not gitignored; refusing to leave a "
                "secret file exposed"
            )
    return problems


# ---------------------------------------------------------------------------------------------
# Optional device actions
# ---------------------------------------------------------------------------------------------


def push_pi(root: Path, target: str, system: str, service: str) -> None:
    source = root / "dist" / "devices" / system / "pi.env"
    if not source.exists():
        die(f"missing {source}; run this script without --push-pi first")
    if shutil.which("scp") is None or shutil.which("ssh") is None:
        die("scp and ssh must be in PATH")

    remote_tmp = f"/tmp/security-camera-pi-{system}.env"
    print(f"scp {os.path.relpath(source, root)} -> {target}:{remote_tmp}")
    subprocess.run(["scp", "-q", str(source), f"{target}:{remote_tmp}"], check=True)

    remote = (
        f"sudo install -m 600 -o root -g pi {remote_tmp} /etc/security-camera-pi.env"
        f" && rm -f {remote_tmp}"
        f" && sudo systemctl restart {service}.service"
    )
    print(f"ssh {target} '{remote}'")
    subprocess.run(["ssh", target, remote], check=True)
    print(f"restarted {service}.service on {target}")


def flash_esp32(root: Path, system: str) -> None:
    esp32_dir = root / "esp32-alert-terminal"
    source = root / "dist" / "devices" / system / "config.h"
    if not source.exists():
        die(f"missing {source}; run this script without --flash-esp32 first")
    target = esp32_dir / "include" / "config.h"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    os.chmod(target, 0o600)
    print(f"copied {os.path.relpath(source, root)} -> {os.path.relpath(target, root)}")

    if shutil.which("pio") is None:
        die("`pio` (PlatformIO) not found in PATH; the config was copied but not flashed")
    print(f"pio run -t upload (cwd={os.path.relpath(esp32_dir, root)})")
    subprocess.run(["pio", "run", "-t", "upload"], cwd=str(esp32_dir), check=True)


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------


def parse_systems(raw: str) -> list[str]:
    systems: list[str] = []
    for chunk in raw.split(","):
        system = chunk.strip()
        if not system:
            continue
        if not SYSTEM_ID_RE.match(system):
            die(
                f"invalid system id {system!r}: must match {SYSTEM_ID_RE.pattern} "
                "(the same rule frontend/lib/edge-router.ts enforces)"
            )
        if system not in systems:
            systems.append(system)
    if not systems:
        die("--systems must name at least one system id")
    return systems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/init_env.py",
        description="Generate and synchronize every environment/config file in this repository.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  scripts/init_env.py\n"
            "  scripts/init_env.py --non-interactive --systems sys-001,sys-002\n"
            "  scripts/init_env.py --systems sys-001 --provision\n"
            "  scripts/init_env.py --rotate\n"
            "  scripts/init_env.py --check\n"
            "  scripts/init_env.py --push-pi pi@cam-001 --system sys-001\n"
            "  scripts/init_env.py --flash-esp32 --system sys-001\n"
        ),
    )
    parser.add_argument(
        "--systems",
        default=DEFAULT_SYSTEMS,
        metavar="IDS",
        help=f"comma-separated camera system ids (default: {DEFAULT_SYSTEMS})",
    )
    parser.add_argument(
        "--rotate",
        action="store_true",
        help="regenerate edge secrets and the local factory-admin password",
    )
    parser.add_argument(
        "--provision",
        action="store_true",
        help="use technician-only Cloudflare credentials to configure a tunnel, DNS, Access, "
        "and the Worker tenant registry",
    )
    parser.add_argument(
        "--non-interactive",
        "-y",
        action="store_true",
        help="never prompt; keep existing values and use built-in defaults",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify existing files (permissions, gitignore, placeholders, cross-file secrets) "
        "without writing anything",
    )
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parent.parent),
        metavar="DIR",
        help="repository root (default: the parent of this script)",
    )
    parser.add_argument(
        "--push-pi",
        metavar="USER@HOST",
        help="after generating, scp the system's pi.env to the Pi and restart its service",
    )
    parser.add_argument(
        "--service",
        default=DEFAULT_PI_SERVICE,
        metavar="NAME",
        help=f"systemd unit restarted by --push-pi (default: {DEFAULT_PI_SERVICE})",
    )
    parser.add_argument(
        "--flash-esp32",
        action="store_true",
        help="copy the system's config.h into esp32-alert-terminal/include/ and run "
        "`pio run -t upload`",
    )
    parser.add_argument(
        "--system",
        metavar="ID",
        help="target system for --push-pi / --flash-esp32 (default: first --systems entry)",
    )
    parser.add_argument("--lan-host", metavar="HOST", help="LAN address of this machine (Pi/ESP32)")
    parser.add_argument("--wifi-ssid", metavar="SSID", help="Wi-Fi SSID for the ESP32 terminals")
    parser.add_argument(
        "--wifi-password", metavar="PASS", help="Wi-Fi password for the ESP32 terminals"
    )
    return parser


def print_report(provisioner: Provisioner) -> None:
    report = provisioner.report
    print()
    print("Files written (mode 600)")
    for path in report.files:
        print(f"  {provisioner.rel(path)}")
    if report.created:
        print()
        print("New values")
        for path, key in report.created:
            print(f"  {path}: {key}")
    if report.rotated:
        print()
        print("Rotated secrets")
        for path, key in report.rotated:
            print(f"  {path}: {key}")
    if report.notes:
        print()
        print("Notes")
        for text in report.notes:
            print(f"  - {text}")


def print_rotation_warnings(root: Path, provisioner: Provisioner) -> None:
    rotated_keys = {key for _, key in provisioner.report.rotated}
    created_keys = {key for _, key in provisioner.report.created}
    mqtt_keys = {"MQTT_BACKEND_PASS", "MQTT_CLIENT_PASS"}
    mqtt_changed = bool(rotated_keys & mqtt_keys)
    mqtt_created = bool((created_keys & mqtt_keys) - rotated_keys)
    stale_volume = mqtt_created and mosquitto_volume_exists()

    if not provisioner.report.rotated and not stale_volume:
        return

    print()
    if provisioner.report.rotated:
        print("!! Secrets were rotated. Follow-up required:")
    else:
        print("!! Follow-up required:")
    if mqtt_changed:
        print("   - MQTT passwords changed. The broker hashes them only on FIRST start, so the")
        print("     volume must be recreated or every client fails to authenticate:")
        print("       docker compose rm -sf mosquitto")
        print(f"       docker volume rm {MOSQUITTO_VOLUME}")
        print("       docker compose up -d mosquitto")
    elif stale_volume:
        print(f"   - MQTT passwords were just generated, but the {MOSQUITTO_VOLUME} volume already")
        print("     exists with older credentials. Recreate it before starting the broker:")
        print("       docker compose rm -sf mosquitto")
        print(f"       docker volume rm {MOSQUITTO_VOLUME}")
    if not provisioner.report.rotated:
        return
    print("   - INTERNAL_API_SECRET changed: update the matching Cloudflare Worker secret and")
    print("     Vercel environment variable; also restart the edge backend.")
    print("   - BFF_SESSION_SECRET changed: every bff_session cookie is invalid; users must")
    print("     sign in again.")
    print("   - Pi / terminal keys changed: re-push each pi.env (--push-pi) and re-flash each")
    print("     ESP32 (--flash-esp32).")
    print("   - Existing factory-admin credentials in dist/provisioning may need to be")
    print("     re-provisioned with --provision.")


def mosquitto_volume_exists() -> bool:
    """True when the broker's data volume is already present (best effort, needs docker)."""
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "volume", "inspect", MOSQUITTO_VOLUME],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def print_credentials(provisioner: Provisioner) -> None:
    env = provisioner.root_env
    print()
    print(f"Credentials stored in {provisioner.rel(env.path)}")
    for system in provisioner.o.systems:
        print(f"  {system}: device credentials are in {provisioner.rel(env.path)}")
    if provisioner.technician_env is not None:
        print(
            "  factory-admin and tunnel credentials: "
            f"{provisioner.rel(provisioner.technician_env.path)}"
        )
    print(f"  shared Cloudflare Access credentials: {provisioner.rel(provisioner.frontend_env.path)}")


def print_next_steps(provisioner: Provisioner, args: argparse.Namespace) -> None:
    first = provisioner.o.systems[0]
    print()
    print("Next steps")
    print("  docker compose up -d --build")
    if not args.provision:
        print(
            "  Run scripts/init_env.py --provision after setting Cloudflare/Worker technician "
            "credentials."
        )
    if not args.push_pi:
        print(f"  scripts/init_env.py --push-pi pi@<host> --system {first}")
    if not args.flash_esp32:
        print(f"  scripts/init_env.py --flash-esp32 --system {first}")


def run_check(root: Path, systems: list[str]) -> int:
    problems: list[str] = []

    root_env = EnvFile(root / ".env")
    frontend_env = EnvFile(root / "frontend" / ".env.local")
    pi_envs = {s: EnvFile(root / "dist" / "devices" / s / "pi.env") for s in systems}
    technician_envs = {
        s: EnvFile(root / "dist" / "provisioning" / s / "technician.env")
        for s in systems
        if (root / "dist" / "provisioning" / s / "technician.env").exists()
    }
    headers: dict[str, str] = {}
    for system in systems:
        path = root / "dist" / "devices" / system / "config.h"
        headers[system] = path.read_text(encoding="utf-8") if path.exists() else ""

    paths = [
        root_env.path,
        frontend_env.path,
        *(env.path for env in pi_envs.values()),
        *(env.path for env in technician_envs.values()),
        *(root / "dist" / "devices" / s / "config.h" for s in systems),
    ]

    existing: list[Path] = []
    for path in paths:
        if not path.exists():
            problems.append(f"missing: {os.path.relpath(path, root)}")
            continue
        existing.append(path)
        mode = path.stat().st_mode & 0o777
        if mode != 0o600:
            problems.append(f"{os.path.relpath(path, root)}: mode {mode:o} (expected 600)")

    env_files = [root_env, frontend_env, *pi_envs.values(), *technician_envs.values()]
    problems += verify_forbidden_values(root, env_files, headers)
    for env in env_files:
        for key in env.duplicate_keys():
            # Compose/dotenv take the last value, so a leftover duplicate silently wins.
            problems.append(
                f"{os.path.relpath(env.path, root)}: {key} is defined more than once"
            )

    def mismatch(path: Path, key: str, shared: str, expected: str | None) -> None:
        if path.exists() and (shared or "") != (expected or ""):
            problems.append(
                f"{os.path.relpath(path, root)}: {key} does not match the root .env value"
            )

    internal = root_env.get("INTERNAL_API_SECRET")
    mismatch(
        frontend_env.path,
        "INTERNAL_API_SECRET",
        frontend_env.get("INTERNAL_API_SECRET"),
        internal,
    )
    mismatch(
        frontend_env.path,
        "BFF_SESSION_SECRET",
        frontend_env.get("BFF_SESSION_SECRET"),
        root_env.get("BFF_SESSION_SECRET"),
    )
    if root_env.get("CF_ACCESS_CLIENT_SECRET") or root_env.get("CF_ACCESS_CLIENT_ID"):
        problems.append(".env: Cloudflare Access credentials belong only in the BFF environment")
    all_tenant_states = {
        path.parent.name: EnvFile(path)
        for path in (root / "dist" / "provisioning").glob("*/technician.env")
    }
    for system in systems:
        tunnel_state_id = all_tenant_states.get(system)
        tunnel_id = tunnel_state_id.get("CLOUDFLARE_TUNNEL_ID") if tunnel_state_id else None
        if not tunnel_id:
            continue
        for other_system, other_env in all_tenant_states.items():
            if other_system != system and other_env.get("CLOUDFLARE_TUNNEL_ID") == tunnel_id:
                problems.append(
                    f"dist/provisioning/{system}/technician.env: tunnel ID is also recorded "
                    f"for {other_system}"
                )

    if (root_env.get("ExternalAuth__InternalSecret") or "") != (internal or ""):
        problems.append(".env: ExternalAuth__InternalSecret does not match INTERNAL_API_SECRET")
    db_url = root_env.get("DB_URL") or ""
    if not db_url.startswith("Host=postgres;") or "Database=security_camera" not in db_url:
        problems.append(".env: DB_URL must target the local postgres Compose service")
    if not root_env.get("POSTGRES_PASSWORD") or (
        f"Password={root_env.get('POSTGRES_PASSWORD')}" not in db_url
    ):
        problems.append(".env: DB_URL password does not match POSTGRES_PASSWORD")
    if root_env.get("NEON_DB_URL"):
        problems.append(".env: NEON_DB_URL must not be configured on a customer edge server")
    for technician_only in (
        "CLOUDFLARE_API_TOKEN",
        "PROVISIONING_API_SECRET",
        "TENANT_CONFIG_READ_SECRET",
    ):
        if root_env.get(technician_only):
            problems.append(f".env: {technician_only} must not be stored on a customer edge server")
    external_auth_url = root_env.get("EXTERNAL_AUTH_URL") or ""
    if not external_auth_url.startswith("https://") or "example.workers.dev" in external_auth_url:
        problems.append(".env: EXTERNAL_AUTH_URL must be the deployed HTTPS Worker URL")
    # PiAuth__ApiKey always belongs to PiAuth__DefaultSystemId, which is not necessarily the
    # first --systems entry.
    default_system = root_env.get("PiAuth__DefaultSystemId") or systems[0]
    if root_env.has(f"PiAuth__Systems__{default_system}"):
        problems.append(
            f".env: PiAuth__Systems__{default_system} duplicates the legacy "
            "PiAuth__ApiKey/PiAuth__DefaultSystemId key"
        )
    if (root_env.get("ExternalAuth__UseStub") or "false").lower() == "true":
        problems.append(".env: ExternalAuth__UseStub must be false")

    for system in systems:
        env = pi_envs[system]
        if env.existed:
            expected = (
                root_env.get("PiAuth__ApiKey")
                if system == default_system
                else root_env.get(f"PiAuth__Systems__{system}")
            )
            mismatch(env.path, "API_KEY", env.get("API_KEY"), expected)
            mismatch(env.path, "PI_API_KEY", env.get("PI_API_KEY"), env.get("API_KEY"))
            if env.get("SYSTEM_ID") != system:
                problems.append(
                    f"{os.path.relpath(env.path, root)}: SYSTEM_ID is {env.get('SYSTEM_ID')!r}, "
                    f"expected {system!r}"
                )

        # The flashed header must carry the same tenant, credential and fallback key.
        text = headers.get(system, "")
        if not text:
            continue
        header_path = os.path.relpath(root / "dist" / "devices" / system / "config.h", root)
        if find_define(text, "SYSTEM_ID") != system:
            problems.append(
                f"{header_path}: SYSTEM_ID is {find_define(text, 'SYSTEM_ID')!r}, "
                f"expected {system!r}"
            )
        if find_define(text, "MQTT_PASSWORD") != (root_env.get("MQTT_CLIENT_PASS") or ""):
            problems.append(f"{header_path}: MQTT_PASSWORD does not match the root .env value")
        terminal_key = root_env.get(f"PiAuth__AlertTerminalSystems__{system}") or ""
        if find_define(text, "FALLBACK_API_KEY") != terminal_key:
            problems.append(
                f"{header_path}: FALLBACK_API_KEY does not match "
                f"PiAuth__AlertTerminalSystems__{system}"
            )

    problems += ensure_gitignore(root, existing, fix=False)

    if problems:
        print(f"check failed: {len(problems)} problem(s)", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    verified = "mode 600, no placeholders"
    if is_git_repo(root):
        verified += ", gitignored"
    print(f"check OK: {len(paths)} file(s) verified ({verified})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.repo_root).resolve()
    if not (root / "compose.yaml").exists():
        die(f"{root} does not look like the repository root (no compose.yaml)")

    systems = parse_systems(args.systems)

    if args.check:
        return run_check(root, systems)
    if args.provision and len(systems) != 1:
        die("--provision requires exactly one --systems entry (one edge site per tunnel)")

    interactive = not args.non_interactive
    if interactive and not sys.stdin.isatty():
        print("note: stdin is not a TTY; running non-interactively")
        interactive = False

    target = args.system or systems[0]
    if target not in systems:
        die(f"--system {target!r} is not listed in --systems ({', '.join(systems)})")

    options = Options(
        root=root,
        systems=systems,
        rotate=args.rotate,
        interactive=interactive,
        lan_host=args.lan_host,
        wifi_ssid=args.wifi_ssid,
        wifi_password=args.wifi_password,
        provision=args.provision,
    )
    provisioner = Provisioner(options)
    try:
        provisioner.run()
    except RuntimeError as exc:
        die(str(exc))
    provisioner.write_all()

    env_files = [
        provisioner.root_env,
        provisioner.frontend_env,
        *provisioner.pi_envs.values(),
    ]
    if provisioner.technician_env is not None:
        env_files.append(provisioner.technician_env)
    problems = verify_forbidden_values(root, env_files, provisioner.config_headers)
    problems += ensure_gitignore(root, provisioner.report.files, fix=True)
    for path in provisioner.report.files:
        mode = path.stat().st_mode & 0o777
        if mode != 0o600:
            problems.append(f"{provisioner.rel(path)}: mode {mode:o} (expected 600)")
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1

    print_report(provisioner)
    print_rotation_warnings(root, provisioner)
    print_credentials(provisioner)
    print_next_steps(provisioner, args)

    try:
        if args.push_pi:
            push_pi(root, args.push_pi, target, args.service)
        if args.flash_esp32:
            flash_esp32(root, target)
    except subprocess.CalledProcessError as exc:
        die(f"device action failed: {exc.cmd[0]} exited with {exc.returncode}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
