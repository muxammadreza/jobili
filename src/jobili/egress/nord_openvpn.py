from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import subprocess
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import anyio
import httpx
import stamina
from cachetools import TTLCache
from more_itertools import roundrobin
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from jobili.proxy import ProxyEndpoint
from jobili.transport.http import HttpTransport

from .bootstrap import RoutedHttpxClient
from .errors import EgressProcessError, EgressSourceError
from .nord import NordServiceCredentials
from .process import ManagedHelperProcess, ensure_tcp_port_available
from .sing_box import SING_BOX_ARTIFACT_MAX_BYTES, SingBoxBinaryManager

_CREDENTIALS_URL = "https://api.nordvpn.com/v1/users/services/credentials"
_RECOMMENDATIONS_URL = "https://api.nordvpn.com/v1/servers/recommendations"
_SERVERS_URL = "https://api.nordvpn.com/v1/servers"
_PROFILE_BASE_URL = "https://downloads.nordcdn.com/configs/files"
_INITIAL_TUNNEL_ADMISSION_ATTEMPTS = 3
# sing-box keeps running after its OpenVPN endpoint gives up, so readiness must recognise the
# terminal log lines instead of waiting out the timeout and reporting a generic "timed out".
_TUNNEL_FAILURE_MARKERS = ("authentication failed", "auth_failed", "client terminated")
_AUTH_FAILURE_MARKERS = ("authentication failed", "auth_failed")
# Nord answers AUTH_FAILED both for wrong service credentials and when the account's
# simultaneous-connection limit (10, shared by the user's own devices, these tunnels, Nord
# SOCKS sessions and NordLynx sessions that linger after their client stopped) is exhausted.
# Either way more attempts right now only add failures, so tunnel provisioning pauses; a later
# refresh re-fetches the credentials, so regenerated credentials are picked up without a restart.
_CREDENTIAL_REJECTION_BACKOFF_SECONDS = 300.0
_SOCKS_STANDBY_START_WAIT_SECONDS = 90.0


# NordLynx is Nord's WireGuard service. sing-box runs it as a userspace (gVisor) endpoint, so
# like the OpenVPN endpoint it needs no root and exposes one local SOCKS listener per tunnel.
_NORDLYNX_TECHNOLOGY = "wireguard_udp"
_NORDLYNX_PORT = 51820
_NORDLYNX_ADDRESS = "10.5.0.2/32"
_NORDLYNX_MTU = 1420
_NORDLYNX_KEEPALIVE_SECONDS = 25
# Nord's in-tunnel resolvers: domain names from socks5h clients must resolve through the
# tunnel, never through the host resolver.
_NORD_TUNNEL_DNS = "103.86.96.100"
# wireguard-go logs this (at debug level) once the server answered the handshake initiation
# that the persistent keepalive sends at startup; it is the only proof the peer is reachable
# and accepted the account key.
_NORDLYNX_READY_MARKER = "received handshake response"

NordVpnTechnology = Literal["nordlynx", "openvpn"]


class NordCredentialsRejected(EgressSourceError):
    """Nord refused an OpenVPN session (AUTH_FAILED): connection limit reached or bad credentials."""


log = logging.getLogger(__name__)

OpenVpnProtocol = Literal["udp", "tcp"]


class _Response(Protocol):
    text: str
    content: bytes

    def raise_for_status(self) -> None: ...
    def json(self) -> object: ...


class _HttpClient(Protocol):
    async def get(self, url: str, **kwargs: object) -> _Response: ...
    async def aclose(self) -> None: ...


class _Helper(Protocol):
    async def start(self) -> None: ...
    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None: ...
    async def wait_output_contains(
        self, text: str, *, timeout_seconds: float, failure_markers: tuple[str, ...] = ()
    ) -> None: ...
    async def close(self) -> None: ...


class _NordTechnologyPivot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: str | None = None


class _NordTechnologyMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    value: Any = None


class _NordTechnology(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identifier: str
    pivot: _NordTechnologyPivot | None = None
    metadata: list[_NordTechnologyMetadata] = Field(default_factory=list)


class _NordCountry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str | None = None


class _NordLocation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    country: _NordCountry | None = None


class _NordServer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    hostname: str
    station: str | None = None
    status: str
    load: int | None = None
    locations: list[_NordLocation] = Field(default_factory=list)
    technologies: list[_NordTechnology] = Field(default_factory=list)

    @property
    def country_code(self) -> str | None:
        for location in self.locations:
            if location.country is not None and location.country.code:
                return location.country.code.upper()
        return None

    def technology_metadata(self, identifier: str, name: str) -> str | None:
        for technology in self.technologies:
            if technology.identifier != identifier:
                continue
            for item in technology.metadata:
                if item.name == name and isinstance(item.value, str) and item.value:
                    return item.value
        return None

    def supports(self, identifier: str) -> bool:
        return any(
            technology.identifier == identifier
            and technology.pivot is not None
            and technology.pivot.status == "online"
            for technology in self.technologies
        )


_NORD_SERVERS = TypeAdapter(list[_NordServer])


@dataclass(frozen=True, slots=True)
class NordOpenVpnProfile:
    protocol: OpenVpnProtocol
    remotes: tuple[tuple[str, int], ...]
    server_name: str
    ca_certificate: str
    tls_auth_key: str
    cipher: str
    auth: str
    mtu: int
    mss_fix: int


@dataclass(slots=True)
class _TunnelSlot:
    index: int
    server: _NordServer
    route: ProxyEndpoint
    helper: _Helper
    config_path: Path


HelperFactory = Callable[[str, tuple[str, ...]], _Helper]
ConfigChecker = Callable[[Path], Awaitable[None]]
PortChecker = Callable[[str, int], Awaitable[None]]
BinaryResolver = Callable[[], Awaitable[Path]]


def _parse_inline_blocks(text: str) -> tuple[list[str], dict[str, str]]:
    lines = text.splitlines()
    ordinary: list[str] = []
    blocks: dict[str, str] = {}
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith("<") and stripped.endswith(">") and not stripped.startswith("</"):
            name = stripped[1:-1]
            if name not in {"ca", "tls-auth"}:
                raise ValueError(f"unsupported inline OpenVPN block: {name}")
            closing = f"</{name}>"
            content: list[str] = []
            index += 1
            while index < len(lines) and lines[index].strip() != closing:
                content.append(lines[index])
                index += 1
            if index >= len(lines):
                raise ValueError(f"unterminated OpenVPN block: {name}")
            blocks[name] = "\n".join(content).strip() + "\n"
        elif stripped:
            ordinary.append(stripped)
        index += 1
    return ordinary, blocks


def parse_nord_openvpn_profile(text: str) -> NordOpenVpnProfile:
    ordinary, blocks = _parse_inline_blocks(text)
    directives: dict[str, list[list[str]]] = {}
    for line in ordinary:
        if line.startswith("#") or line.startswith(";"):
            continue
        tokens = shlex.split(line, comments=True, posix=True)
        if not tokens:
            continue
        directives.setdefault(tokens[0], []).append(tokens[1:])

    def one(name: str) -> list[str]:
        values = directives.get(name, [])
        if len(values) != 1:
            raise ValueError(f"Nord OpenVPN profile requires exactly one {name} directive")
        return values[0]

    proto = one("proto")
    if proto not in (["udp"], ["tcp"]):
        raise ValueError("unsupported Nord OpenVPN protocol")
    protocol = cast(OpenVpnProtocol, proto[0])

    remotes: list[tuple[str, int]] = []
    for remote in directives.get("remote", []):
        if len(remote) < 2:
            raise ValueError("invalid Nord OpenVPN remote directive")
        try:
            port = int(remote[1])
        except ValueError as exc:
            raise ValueError("invalid Nord OpenVPN remote port") from exc
        if not 1 <= port <= 65535:
            raise ValueError("invalid Nord OpenVPN remote port")
        remotes.append((remote[0], port))
    if not remotes:
        raise ValueError("Nord OpenVPN profile has no remote servers")

    verify = one("verify-x509-name")
    if len(verify) != 1 or not verify[0].startswith("CN="):
        raise ValueError("unsupported Nord OpenVPN certificate-name contract")
    server_name = verify[0][3:]
    if not server_name:
        raise ValueError("Nord OpenVPN server name is empty")

    remote_cert_tls = one("remote-cert-tls")
    if remote_cert_tls != ["server"]:
        raise ValueError("Nord OpenVPN profile must verify a server certificate")
    key_direction = one("key-direction")
    if key_direction != ["1"]:
        raise ValueError("unsupported Nord OpenVPN tls-auth key direction")
    cipher = one("cipher")
    if cipher != ["AES-256-CBC"]:
        raise ValueError("unsupported Nord OpenVPN fallback cipher")
    auth = one("auth")
    if auth != ["SHA512"]:
        raise ValueError("unsupported Nord OpenVPN auth digest")
    comp_lzo = one("comp-lzo")
    if comp_lzo != ["no"]:
        raise ValueError("Nord OpenVPN compression must remain disabled")
    reneg_sec = one("reneg-sec")
    if reneg_sec != ["0"]:
        raise ValueError("unsupported Nord OpenVPN renegotiation policy")
    if "auth-user-pass" not in directives:
        raise ValueError("Nord OpenVPN profile requires service credentials")

    try:
        mtu = int(one("tun-mtu")[0])
        mss_fix = int(one("mssfix")[0])
    except (IndexError, ValueError) as exc:
        raise ValueError("invalid Nord OpenVPN MTU/MSS contract") from exc

    ca = blocks.get("ca")
    tls_auth = blocks.get("tls-auth")
    if not ca or not tls_auth:
        raise ValueError("Nord OpenVPN profile requires inline CA and tls-auth material")

    return NordOpenVpnProfile(
        protocol=protocol,
        remotes=tuple(remotes),
        server_name=server_name,
        ca_certificate=ca,
        tls_auth_key=tls_auth,
        cipher=cipher[0],
        auth=auth[0],
        mtu=mtu,
        mss_fix=mss_fix,
    )


def build_sing_box_openvpn_config(
    profile: NordOpenVpnProfile,
    *,
    credentials: NordServiceCredentials,
    socks_port: int,
) -> dict[str, Any]:
    network = profile.protocol
    return {
        "log": {"level": "info", "timestamp": True},
        "endpoints": [
            {
                "type": "openvpn-client",
                "tag": "nord-openvpn",
                "mode": "tls",
                "servers": [
                    {"server": host, "server_port": port, "network": network}
                    for host, port in profile.remotes
                ],
                "remote_random": True,
                "username": credentials.username.get_secret_value(),
                "password": credentials.password.get_secret_value(),
                "tls": {
                    "server_name": profile.server_name,
                    "certificate": profile.ca_certificate,
                    "remote_certificate_tls": "server",
                    "control_wrap": {
                        "type": "tls_auth",
                        "key": profile.tls_auth_key,
                        "direction": "client",
                    },
                },
                "data_ciphers": ["AES-256-GCM", "AES-128-GCM", profile.cipher],
                "data_ciphers_fallback": profile.cipher,
                "auth": profile.auth,
                "mss_fix": profile.mss_fix,
                "compression_lzo": "no",
                "allow_compression": "no",
                "renegotiate_disabled": True,
                "system": False,
                "mtu": profile.mtu,
                "redirect_gateway": True,
            }
        ],
        "inbounds": [
            {
                "type": "socks",
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "listen_port": socks_port,
            }
        ],
        "route": {"final": "nord-openvpn"},
    }


def build_sing_box_nordlynx_config(
    *,
    server_address: str,
    server_public_key: str,
    private_key: str,
    socks_port: int,
) -> dict[str, Any]:
    return {
        # debug is required for the handshake readiness marker (see _NORDLYNX_READY_MARKER).
        "log": {"level": "debug", "timestamp": True},
        "dns": {
            "servers": [
                {"type": "udp", "tag": "nord-dns", "server": _NORD_TUNNEL_DNS, "detour": "nord-wg"},
            ],
            "final": "nord-dns",
            "strategy": "ipv4_only",
        },
        "endpoints": [
            {
                "type": "wireguard",
                "tag": "nord-wg",
                "system": False,
                "mtu": _NORDLYNX_MTU,
                "address": [_NORDLYNX_ADDRESS],
                "private_key": private_key,
                "peers": [
                    {
                        "address": server_address,
                        "port": _NORDLYNX_PORT,
                        "public_key": server_public_key,
                        "allowed_ips": ["0.0.0.0/0"],
                        "persistent_keepalive_interval": _NORDLYNX_KEEPALIVE_SECONDS,
                    }
                ],
            }
        ],
        "inbounds": [
            {
                "type": "socks",
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "listen_port": socks_port,
            }
        ],
        "route": {"final": "nord-wg", "default_domain_resolver": "nord-dns"},
    }


class NordOpenVpnEgressSource:
    """Managed Nord VPN tunnels (NordLynx/WireGuard by default, or OpenVPN) behind local SOCKS."""

    source = "nord"
    requires_routed_http = True
    startup_priority = -20
    deduplicate_exit_ips = True
    qualification_attempts = 1
    qualification_snapshot_attempts = 2
    qualification_snapshot_wait_seconds = 0.25

    def __init__(
        self,
        access_token: Any,
        *,
        binary: str | None,
        state_dir: Path,
        active_tunnels: int,
        initial_publish_tunnels: int = 1,
        serving_min_tunnels: int | None = None,
        candidate_limit: int,
        base_port: int,
        protocol: OpenVpnProtocol,
        rotate_after_successes: int,
        technology: NordVpnTechnology = "openvpn",
        preferred_country_id: int | None = None,
        ready_timeout_seconds: float,
        refresh_interval_seconds: float = 5.0,
        profile_cache_seconds: float = 86400.0,
        server_failure_cooldown_seconds: float = 900.0,
        exit_budget_rotation_interval_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        client: _HttpClient | None = None,
        helper_factory: HelperFactory | None = None,
        config_checker: ConfigChecker | None = None,
        port_checker: PortChecker | None = None,
        binary_resolver: BinaryResolver | None = None,
    ) -> None:
        if not 1 <= active_tunnels <= 10:
            raise ValueError("Nord active tunnel count must be between 1 and 10")
        if not 1 <= initial_publish_tunnels <= active_tunnels:
            raise ValueError("Nord initial publish target must be between 1 and the active tunnel target")
        serving_min_tunnels = active_tunnels if serving_min_tunnels is None else serving_min_tunnels
        if not 1 <= serving_min_tunnels <= active_tunnels:
            raise ValueError("Nord serving tunnel floor must be between 1 and the active tunnel target")
        if candidate_limit < active_tunnels:
            raise ValueError("Nord OpenVPN candidate limit must cover the active tunnel target")
        if rotate_after_successes < 1:
            raise ValueError("Nord route rotation success budget must be positive")
        self._access_token = access_token
        self._state_dir = Path(state_dir)
        if binary_resolver is not None:
            self._binary_resolver = binary_resolver
        else:
            binary_manager = SingBoxBinaryManager(
                state_dir=self._state_dir,
                explicit_binary=binary,
                download=self._download_sing_box,
            )
            self._binary_resolver = binary_manager.resolve
        self._binary: str | None = None
        self.active_route_target = active_tunnels
        self.serving_route_floor = serving_min_tunnels
        self.pool_max_concurrency = active_tunnels
        self.pool_healthy_retirement_floor = serving_min_tunnels
        # Rotating a tunnel off an exit a provider has spent opens a new Nord session; the
        # account allows ten at a time and a closed session lingers for a while, so these
        # rotations are spaced instead of following the provider's pace.
        self.pool_exit_budget_rotation_interval_seconds = max(exit_budget_rotation_interval_seconds, 0.0)
        self.initial_publish_tunnels = initial_publish_tunnels
        self.qualification_target_routes = initial_publish_tunnels
        self.qualification_concurrency = active_tunnels
        self.refresh_interval_seconds = max(refresh_interval_seconds, 1.0)
        self.refresh_immediately = True
        self.refresh_during_start = True
        self._candidate_limit = candidate_limit
        self._base_port = base_port
        self._protocol = protocol
        self._vpn_technology: NordVpnTechnology = technology
        # Nord's recommendations otherwise follow the geolocation of whichever egress route made
        # the API call (often a Tor exit abroad); the target sites here are Canadian.
        self._preferred_country_id = preferred_country_id
        self._technology = _NORDLYNX_TECHNOLOGY if technology == "nordlynx" else f"openvpn_{protocol}"
        self._rotate_after_successes = rotate_after_successes
        self._ready_timeout_seconds = ready_timeout_seconds
        self._profile_cache_seconds = max(profile_cache_seconds, 0.0)
        self._preferred_country_codes: set[str] = set()
        self._failed_servers: TTLCache[int, None] = TTLCache(
            maxsize=max(candidate_limit, 1),
            ttl=max(server_failure_cooldown_seconds, 0.0),
            timer=clock,
        )
        self._client: _HttpClient | RoutedHttpxClient | None = client
        self._helper_factory = helper_factory or (
            lambda name, argv: ManagedHelperProcess(name, argv, shutdown_grace_seconds=0.5)
        )
        self._config_checker = config_checker or self._check_config
        self._port_checker = port_checker or self._check_port
        self._credentials: NordServiceCredentials | None = None
        self._reserve: deque[_NordServer] = deque()
        self._slots: dict[int, _TunnelSlot] = {}
        self._route_to_slot: dict[str, int] = {}
        self._closed = False
        self._provisioning_lock = asyncio.Lock()
        self._clock = clock
        self._credentials_rejected_until = 0.0
        self._start_finished = asyncio.Event()
        self._refresh_backoff_seconds = 0.0
        self._refresh_backoff_until = 0.0

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        if self._client is None:
            return ()
        if self._closed:
            raise EgressSourceError(self.source, "source is closed")
        if self.credentials_rejected:
            # A retried start must not respawn tunnels the servers just refused; refresh()
            # re-reads the credentials once the pause ends.
            self._start_finished.set()
            raise NordCredentialsRejected(self.source, "OpenVPN authentication is paused after AUTH_FAILED")
        try:
            return await self._start()
        finally:
            self._start_finished.set()

    async def socks_standby(self) -> bool:
        """Whether the Nord SOCKS fallback should stay idle: these tunnels serve (or are starting)."""
        if self._closed:
            return False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._start_finished.wait(), _SOCKS_STANDBY_START_WAIT_SECONDS)
        return bool(self._slots)

    async def _start(self) -> tuple[ProxyEndpoint, ...]:
        self._prepare_state_dirs()
        # Tunnel configs embed the account's credentials; a previous run that was killed never
        # removed its own. No tunnel of this process exists yet, so every leftover is stale.
        for stale in self._runtime_dir.glob("slot-*.json"):
            stale.unlink(missing_ok=True)
        try:
            binary_path, credentials, servers = await asyncio.gather(
                self._binary_resolver(),
                self._fetch_credentials(),
                self._fetch_recommended_servers(),
            )
            self._binary = str(binary_path)
            self._credentials = credentials
            self._reserve = deque(servers)
            async with self._provisioning_lock:
                async for attempt in stamina.retry_context(
                    on=_retryable_admission_error,
                    attempts=_INITIAL_TUNNEL_ADMISSION_ATTEMPTS,
                    timeout=None,
                    wait_initial=0.0,
                    wait_max=0.0,
                    wait_jitter=0.0,
                ):
                    with attempt:
                        await self._fill_slots(
                            tuple(range(self.active_route_target)),
                            required_total=self.initial_publish_tunnels,
                            max_waves=1,
                        )
                        if len(self._slots) < self.initial_publish_tunnels and self.credentials_rejected:
                            raise NordCredentialsRejected(self.source, "Nord refused every OpenVPN session")
                        if len(self._slots) < self.initial_publish_tunnels:
                            raise EgressSourceError(
                                self.source,
                                "OpenVPN initial serving floor unavailable after candidate wave",
                            )
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            await self._close_slots(tuple(self._slots))
            if isinstance(exc, EgressSourceError):
                raise
            raise EgressSourceError(self.source, "OpenVPN tunnel startup failed") from exc
        return self._current_routes()

    def bind_http_transport(self, transport: HttpTransport) -> None:
        if self._client is None:
            self._client = RoutedHttpxClient(transport)

    async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
        return await self.start()

    async def _download_sing_box(self, url: str) -> bytes:
        if self._client is None:
            raise EgressSourceError(self.source, "routed HTTP is unavailable")
        response = await self._client.get(
            url,
            timeout=60.0,
            follow_redirects=True,
            max_response_bytes=SING_BOX_ARTIFACT_MAX_BYTES,
        )
        response.raise_for_status()
        return response.content

    @property
    def credentials_rejected(self) -> bool:
        return self._clock() < self._credentials_rejected_until

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        if self._closed or self._binary is None:
            return self._current_routes()
        if self.credentials_rejected or self._clock() < self._refresh_backoff_until:
            return self._current_routes()
        async with self._provisioning_lock:
            # Re-check under the lock: a refresh that queued behind start() (refresh_during_start)
            # must not retry right after start() recorded AUTH_FAILED.
            if self.credentials_rejected:
                return self._current_routes()
            if self._credentials is None or self._credentials_rejected_until:
                # Re-read the credentials after a rejection (or a failed start): the user may
                # have regenerated them in Nord Account since.
                try:
                    self._credentials = await self._fetch_credentials()
                except EgressSourceError:
                    return self._current_routes()
                self._credentials_rejected_until = 0.0
            missing = tuple(
                index for index in range(self.active_route_target) if index not in self._slots
            )
            if missing:
                before = len(self._slots)
                with contextlib.suppress(NordCredentialsRejected):
                    await self._fill_slots(
                        missing,
                        required_total=self.active_route_target,
                        max_waves=3,
                    )
                self._note_refresh_progress(progressed=len(self._slots) > before)
            return self._current_routes()

    def _note_refresh_progress(self, *, progressed: bool) -> None:
        """Back off refresh waves that start no tunnel at all.

        The source is refreshed every few seconds and each refresh may try three waves of
        candidates; when every candidate keeps failing (network, Nord outage) that burns
        through the server catalog and blacklists healthy servers for the failure cooldown.
        """
        if progressed:
            self._refresh_backoff_seconds = 0.0
            self._refresh_backoff_until = 0.0
            return
        self._refresh_backoff_seconds = min(max(self._refresh_backoff_seconds * 2, 30.0), 600.0)
        self._refresh_backoff_until = self._clock() + self._refresh_backoff_seconds

    async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
        if self._closed:
            return ()
        async with self._provisioning_lock:
            slot_indexes: list[int] = []
            for route_id in route_ids:
                slot = self._route_to_slot.get(route_id)
                if slot is not None and slot not in slot_indexes:
                    slot_indexes.append(slot)
            await self._close_slots(tuple(slot_indexes))
            if not slot_indexes:
                return ()
            await self._fill_slots(
                tuple(slot_indexes),
                required_total=self.active_route_target,
                max_waves=1,
            )
            return tuple(
                self._slots[index].route for index in sorted(slot_indexes) if index in self._slots
            )

    async def discard_routes(self, route_ids: tuple[str, ...]) -> None:
        """Stop tunnels the runtime decided not to publish, without starting replacements."""
        async with self._provisioning_lock:
            slot_indexes = tuple(
                slot for route_id in route_ids if (slot := self._route_to_slot.get(route_id)) is not None
            )
            await self._close_slots(slot_indexes)

    async def close(self) -> None:
        already_closed = self._closed
        self._closed = True
        async with self._provisioning_lock:
            if already_closed:
                return
            await self._close_slots(tuple(self._slots))

    def _prepare_state_dirs(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._state_dir, 0o700)
        self._runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._runtime_dir, 0o700)
        self._profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._profile_dir, 0o700)

    @property
    def _runtime_dir(self) -> Path:
        return self._state_dir / "nord-openvpn" / "runtime"

    @property
    def _profile_dir(self) -> Path:
        return self._state_dir / "nord-openvpn" / "profiles"

    async def _fill_slots(
        self,
        slots: tuple[int, ...],
        *,
        required_total: int | None = None,
        max_waves: int | None = None,
    ) -> None:
        required_total = self.active_route_target if required_total is None else required_total
        missing = list(slots)
        attempted_server_ids: set[int] = set()
        catalog_refreshed = False
        waves = 0
        while missing:
            if max_waves is not None and waves >= max_waves:
                return
            active_server_ids = {slot.server.id for slot in self._slots.values()}
            while self._reserve and (
                self._reserve[0].id in active_server_ids
                or self._reserve[0].id in attempted_server_ids
                or self._reserve[0].id in self._failed_servers
            ):
                self._reserve.popleft()

            if not self._reserve:
                if catalog_refreshed:
                    break
                refreshed = await self._fetch_global_servers()
                self._reserve = deque(
                    server
                    for server in refreshed
                    if server.id not in active_server_ids
                    and server.id not in attempted_server_ids
                    and server.id not in self._failed_servers
                )
                catalog_refreshed = True
                if not self._reserve:
                    break

            assignments: list[tuple[int, _NordServer]] = []
            for slot_index in tuple(missing):
                while self._reserve:
                    server = self._reserve.popleft()
                    if (
                        server.id in active_server_ids
                        or server.id in attempted_server_ids
                        or server.id in self._failed_servers
                    ):
                        continue
                    attempted_server_ids.add(server.id)
                    assignments.append((slot_index, server))
                    break
            if not assignments:
                continue

            waves += 1
            results = await asyncio.gather(
                *(self._start_tunnel(slot_index, server) for slot_index, server in assignments),
                return_exceptions=True,
            )
            rejection = next((result for result in results if isinstance(result, NordCredentialsRejected)), None)
            if rejection is not None:
                # Not the server's fault: keep it out of the failure cooldown, keep the tunnels
                # this wave did open, and stop adding sessions until the pause ends.
                self._record_credentials_rejected(rejection)
            for (slot_index, server), result in zip(assignments, results, strict=True):
                if isinstance(result, NordCredentialsRejected):
                    continue
                if isinstance(result, BaseException):
                    self._failed_servers[server.id] = None
                    cause = result.__cause__
                    log.info(
                        "nord_openvpn_candidate_failed",
                        extra={
                            "slot": slot_index,
                            "server_id": server.id,
                            "server_hostname": server.hostname,
                            "error_type": type(result).__name__,
                            # The wrapper alone hides why the tunnel failed (timeout vs. auth vs.
                            # local port/config); keep the cause and the helper's last lines.
                            "cause_type": type(cause).__name__ if cause is not None else None,
                            "cause": _short_reason(cause),
                            "helper_tail": list(getattr(result, "helper_tail", ())),
                        },
                    )
                    continue
                self._failed_servers.pop(server.id, None)
                log.info(
                    "nord_openvpn_tunnel_ready",
                    extra={
                        "technology": self._vpn_technology,
                        "country": server.country_code,
                        "slot": slot_index,
                        "server_id": server.id,
                        "server_hostname": server.hostname,
                    },
                )
                self._slots[slot_index] = result
                self._route_to_slot[result.route.id] = slot_index
                if slot_index in missing:
                    missing.remove(slot_index)
            if len(self._slots) >= required_total or rejection is not None:
                return

        if missing and len(self._slots) < required_total and max_waves is None:
            raise EgressSourceError(
                self.source,
                f"OpenVPN reserve exhausted with {len(missing)} tunnel slots unavailable",
            )

    async def _start_tunnel(self, slot_index: int, server: _NordServer) -> _TunnelSlot:
        credentials = self._credentials
        if credentials is None:
            raise EgressSourceError(self.source, "Nord credentials are unavailable")
        port = self._base_port + slot_index
        config_path: Path | None = None
        helper: _Helper | None = None
        try:
            await self._port_checker("127.0.0.1", port)
            if self._vpn_technology == "nordlynx":
                config = self._nordlynx_config(server, credentials, port)
                ready_marker = _NORDLYNX_READY_MARKER
            else:
                profile_text = await self._load_profile(server.hostname)
                profile = parse_nord_openvpn_profile(profile_text)
                if profile.protocol != self._protocol:
                    raise EgressSourceError(self.source, "Nord profile protocol did not match configured protocol")
                config = build_sing_box_openvpn_config(
                    profile,
                    credentials=credentials,
                    socks_port=port,
                )
                ready_marker = "tunnel established"
            config_path = self._write_runtime_config(slot_index, server.id, config)
            await self._config_checker(config_path)
            route_id = f"nord:{self._vpn_technology}:{server.id}"
            binary = self._binary
            if binary is None:
                raise EgressProcessError(self.source, "sing-box binary is unavailable")
            helper = self._helper_factory(
                route_id,
                (binary, "run", "-c", str(config_path)),
            )
            await helper.start()
            await helper.wait_tcp_ready(
                "127.0.0.1",
                port,
                timeout_seconds=min(self._ready_timeout_seconds, 5.0),
            )
            await helper.wait_output_contains(
                ready_marker,
                timeout_seconds=self._ready_timeout_seconds,
                failure_markers=_TUNNEL_FAILURE_MARKERS,
            )
            route = ProxyEndpoint(
                id=route_id,
                url=f"socks5h://127.0.0.1:{port}",
                source=self.source,
                country=server.country_code,
                max_concurrency=1,
                supports_browser=True,
                supports_static=True,
                trust_class="trusted",
                retire_after_successes=self._rotate_after_successes,
                replaceable=True,
            )
            return _TunnelSlot(
                index=slot_index,
                server=server,
                route=route,
                helper=helper,
                config_path=config_path,
            )
        except asyncio.CancelledError:
            if helper is not None:
                await helper.close()
            if config_path is not None:
                config_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            helper_tail = _redacted_diagnostics(tuple(getattr(helper, "diagnostics", ()) or ()))
            if helper is not None:
                await helper.close()
            if config_path is not None:
                config_path.unlink(missing_ok=True)
            failure_line = str(getattr(exc, "line", "") or "").casefold()
            error: EgressSourceError
            if any(marker in failure_line for marker in _AUTH_FAILURE_MARKERS):
                error = NordCredentialsRejected(self.source, "Nord rejected the service credentials (AUTH_FAILED)")
            else:
                error = EgressSourceError(self.source, "Nord VPN candidate failed to become ready")
            error.add_note(f"cause={type(exc).__name__}")
            setattr(error, "helper_tail", helper_tail)  # noqa: B010
            raise error from exc

    def _nordlynx_config(
        self,
        server: _NordServer,
        credentials: NordServiceCredentials,
        port: int,
    ) -> dict[str, Any]:
        public_key = server.technology_metadata(_NORDLYNX_TECHNOLOGY, "public_key")
        if not server.station or not public_key:
            raise EgressSourceError(self.source, "Nord server lacks a NordLynx station or public key")
        return build_sing_box_nordlynx_config(
            server_address=server.station,
            server_public_key=public_key,
            private_key=credentials.nordlynx_private_key.get_secret_value(),
            socks_port=port,
        )

    def _record_credentials_rejected(self, rejection: NordCredentialsRejected) -> None:
        first = self._credentials_rejected_until == 0.0
        self._credentials_rejected_until = self._clock() + _CREDENTIAL_REJECTION_BACKOFF_SECONDS
        log.log(
            logging.WARNING if first else logging.INFO,
            "nord_openvpn_credentials_rejected",
            extra={
                "backoff_seconds": _CREDENTIAL_REJECTION_BACKOFF_SECONDS,
                "helper_tail": list(getattr(rejection, "helper_tail", ())),
                "active_tunnels": len(self._slots),
                "action": (
                    "Nord refused an OpenVPN session (AUTH_FAILED). Usually the account's 10 "
                    "simultaneous connections are in use (own devices, these tunnels, Nord SOCKS "
                    "sessions, recently stopped NordLynx sessions); otherwise regenerate the service "
                    "credentials under Nord Account > NordVPN > Set up NordVPN manually. New tunnels "
                    "are paused; open tunnels keep serving."
                ),
            },
        )

    async def _close_slots(self, slots: tuple[int, ...]) -> None:
        closing: list[_TunnelSlot] = []
        for slot_index in slots:
            slot = self._slots.pop(slot_index, None)
            if slot is None:
                continue
            self._route_to_slot.pop(slot.route.id, None)
            closing.append(slot)
        if not closing:
            return
        await asyncio.gather(*(slot.helper.close() for slot in closing), return_exceptions=False)
        for slot in closing:
            slot.config_path.unlink(missing_ok=True)

    async def _fetch_credentials(self) -> NordServiceCredentials:
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            response = await self._client.get(
                _CREDENTIALS_URL,
                auth=("token", self._access_token.get_secret_value()),
                timeout=10.0,
            )
            response.raise_for_status()
            return NordServiceCredentials.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError(self.source, "credential discovery failed") from exc

    async def _fetch_recommended_servers(self) -> list[_NordServer]:
        preferred_limit = min(self._candidate_limit, 32)
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            params: dict[str, object] = {
                "limit": preferred_limit,
                "filters[servers_technologies][identifier]": self._technology,
            }
            if self._preferred_country_id is not None:
                params["filters[country_id]"] = self._preferred_country_id
            response = await self._client.get(
                _RECOMMENDATIONS_URL,
                params=params,
                timeout=15.0,
            )
            response.raise_for_status()
            parsed = _NORD_SERVERS.validate_python(response.json())
        except (httpx.HTTPError, ValidationError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError(self.source, "recommended server discovery failed") from exc
        recommended = [
            server
            for server in parsed
            if server.status == "online"
            and server.supports(self._technology)
            and server.id not in self._failed_servers
        ][:preferred_limit]
        self._preferred_country_codes.update(
            server.country_code for server in recommended if server.country_code is not None
        )
        return recommended

    async def _fetch_global_servers(self) -> list[_NordServer]:
        discovery_limit = min(max(self._candidate_limit * 4, self._candidate_limit), 2048)
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            response = await self._client.get(
                _SERVERS_URL,
                params={
                    "limit": discovery_limit,
                    "filters[servers.status]": "online",
                    "filters[servers_technologies][identifier]": self._technology,
                },
                timeout=30.0,
            )
            response.raise_for_status()
            parsed = _NORD_SERVERS.validate_python(response.json())
        except (httpx.HTTPError, ValidationError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError(self.source, "global server discovery failed") from exc

        eligible = [
            server
            for server in parsed
            if server.status == "online"
            and server.supports(self._technology)
            and server.id not in self._failed_servers
        ]
        by_country: dict[str, list[_NordServer]] = defaultdict(list)
        for server in sorted(
            eligible,
            key=lambda item: (item.load if item.load is not None else 101, item.id),
        ):
            by_country[server.country_code or "ZZ"].append(server)
        sorted_groups = sorted(
            by_country.values(),
            key=lambda group: (
                group[0].load if group[0].load is not None else 101,
                group[0].country_code or "ZZ",
            ),
        )
        preferred_groups = [
            group
            for group in sorted_groups
            if (group[0].country_code or "ZZ") in self._preferred_country_codes
        ]
        fallback_groups = [
            group
            for group in sorted_groups
            if (group[0].country_code or "ZZ") not in self._preferred_country_codes
        ]
        preferred = roundrobin(*preferred_groups) if preferred_groups else ()
        fallback = roundrobin(*fallback_groups) if fallback_groups else ()
        return list(islice((*preferred, *fallback), self._candidate_limit))

    async def _load_profile(self, hostname: str) -> str:
        suffix = self._protocol
        path = self._profile_dir / f"{hostname}.{suffix}.ovpn"
        if path.exists() and self._profile_cache_seconds > 0:
            age = max(time.time() - path.stat().st_mtime, 0.0)
            if age <= self._profile_cache_seconds:
                return path.read_text(encoding="utf-8")
        url = f"{_PROFILE_BASE_URL}/ovpn_{suffix}/servers/{hostname}.{suffix}.ovpn"
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            response = await self._client.get(url, timeout=15.0)
            response.raise_for_status()
            text = response.text
            parse_nord_openvpn_profile(text)
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError(self.source, "profile discovery failed") from exc
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(path)
        os.chmod(path, 0o600)
        return text

    def _write_runtime_config(
        self,
        slot_index: int,
        server_id: int,
        config: dict[str, Any],
    ) -> Path:
        path = self._runtime_dir / f"slot-{slot_index:02d}-{server_id}.json"
        path.write_text(json.dumps(config, separators=(",", ":")), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    async def _check_config(self, path: Path) -> None:
        binary = self._binary
        if binary is None:
            raise EgressProcessError(self.source, "sing-box binary is unavailable")
        try:
            result = await anyio.run_process(
                (binary, "check", "-c", str(path)),
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise EgressProcessError(self.source, "sing-box capability check failed") from exc
        if result.returncode != 0:
            raise EgressProcessError(self.source, "sing-box tunnel/gVisor capability check failed")

    async def _check_port(self, host: str, port: int) -> None:
        await ensure_tcp_port_available(host, port, source=self.source)

    def _current_routes(self) -> tuple[ProxyEndpoint, ...]:
        return tuple(self._slots[index].route for index in sorted(self._slots))


_SECRET_LINE_MARKERS = ("password", "passwd", "username", "auth-user-pass", "token", "secret", "credential")


def _redacted_diagnostics(lines: tuple[str, ...], *, limit: int = 6) -> tuple[str, ...]:
    tail: list[str] = []
    for line in lines[-limit:]:
        lowered = line.casefold()
        tail.append("[redacted]" if any(marker in lowered for marker in _SECRET_LINE_MARKERS) else line[:200])
    return tuple(tail)


def _short_reason(exc: BaseException | None) -> str | None:
    if exc is None:
        return None
    text = " ".join(str(exc).split())
    lowered = text.casefold()
    if any(marker in lowered for marker in _SECRET_LINE_MARKERS):
        return "[redacted]"
    return text[:200] or None


def _retryable_admission_error(exc: Exception) -> bool:
    return isinstance(exc, EgressSourceError) and not isinstance(exc, NordCredentialsRejected)
