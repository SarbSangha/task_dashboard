"""Fan realtime notifications out to every uvicorn worker on this host.

Production runs `uvicorn --workers N` (ecosystem.config.cjs). Each worker
process has its own NotificationHub, i.e. its own set of open WebSockets, so a
chat message handled by worker A could never reach a user whose socket lives
on worker B - the notification was silently lost and only showed up when the
panel's 90 s poll caught up.

Every worker binds a UDP socket on 127.0.0.1 and advertises its port as a small
file in a shared directory. Publishing sends the payload to every peer port;
peers deliver it to their own sockets only (no re-publish, no web push). The
directory name is derived from DATABASE_URL so two unrelated backends on one
machine (e.g. a dev server on :8001 against another database) never exchange
notifications for colliding user ids.

Datagrams on loopback are not lost under normal load; if a peer is gone its
port file goes stale (heartbeat-refreshed mtime) and is skipped, then pruned.

Round 11 (ARCH-R11-03): this bus is HOST-LOCAL by design. The backend runs on ONE host
(render.yaml has no numInstances; the droplet runs one pm2 app). A second host or Render
instance would silently lose every live chat / task / outbox event for users whose socket
is on the other host. That used to fail silently. Each worker now announces its host in Redis
(when Redis is configured) on every heartbeat. When more than one host shows up, or
BACKEND_HOST_COUNT > 1 is set, the log says so loudly and /health shows it
("other_hosts"). Before scaling out, move the fan-out to Redis pub/sub (see SETUP.md).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import socket
import tempfile
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

PEER_STALE_SECONDS = 90
PEER_PRUNE_SECONDS = 600
HEARTBEAT_SECONDS = 30
# Loopback UDP tops out just under 64 KiB; keep headroom for the envelope.
MAX_DATAGRAM_BYTES = 60_000

DeliverFn = Callable[[int, dict], Awaitable[None]]
HOST_REGISTRY_TTL_SECONDS = HEARTBEAT_SECONDS * 4
MULTI_HOST_WARN_EVERY_SECONDS = 600


def _scope_digest() -> str:
    scope = (os.getenv("DATABASE_URL") or "default").encode("utf-8")
    return hashlib.sha1(scope).hexdigest()[:12]


def _bus_directory() -> Path:
    override = (os.getenv("NOTIFICATION_BUS_DIR") or "").strip()
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / f"rmw-notify-{_scope_digest()}"


def _host_identity() -> str:
    return (os.getenv("RENDER_INSTANCE_ID") or "").strip() or socket.gethostname() or "unknown-host"


def declared_host_count() -> int:
    try:
        return max(1, int((os.getenv("BACKEND_HOST_COUNT") or "1").strip() or 1))
    except ValueError:
        return 1


MULTI_HOST_MESSAGE = (
    "REALTIME IS HOST-LOCAL: %s backend hosts share this database (%s). Live chat, task and outbox "
    "notifications only reach users connected to the SAME host - the others see them only on the next "
    "poll. Run one backend host, or move the notification fan-out to Redis pub/sub first."
)


# Round 9 (SEC-B2-05): the bus was unauthenticated loopback UDP - any local process
# could inject a notification into any user's live feed, or register a fake peer
# in a shared temp folder to receive everyone's. Datagrams are now HMAC-signed with
# a key derived from SECRET_KEY (same on every worker) and the folder is owner-only.
_MAC_HEX = 64


def _bus_key() -> bytes:
    secret = (os.getenv("SECRET_KEY") or "").strip() or "rmw-dev-secret-key-change-me"
    return hashlib.sha256(("notification-bus:" + secret).encode("utf-8")).digest()


def _sign(data: bytes) -> bytes:
    return hmac.new(_bus_key(), data, hashlib.sha256).hexdigest().encode("ascii") + b"." + data


def _verify(datagram: bytes) -> Optional[bytes]:
    if len(datagram) <= _MAC_HEX + 1 or datagram[_MAC_HEX:_MAC_HEX + 1] != b".":
        return None
    mac, data = datagram[:_MAC_HEX], datagram[_MAC_HEX + 1:]
    expected = hmac.new(_bus_key(), data, hashlib.sha256).hexdigest().encode("ascii")
    return data if hmac.compare_digest(mac, expected) else None


def _directory_is_private(directory: Path) -> bool:
    """POSIX: owned by us and not writable by group / others. (Windows: per-user temp.)"""
    if os.name != "posix":
        return True
    try:
        info = directory.stat()
    except OSError:
        return False
    return info.st_uid == os.getuid() and not (info.st_mode & 0o022)


def _encode_unsigned(user_id: int, payload: dict) -> Optional[bytes]:
    limit = MAX_DATAGRAM_BYTES - _MAC_HEX - 1
    data = json.dumps({"u": int(user_id), "p": payload}, default=str, separators=(",", ":")).encode("utf-8")
    if len(data) <= limit:
        return data
    # Clients re-fetch the thread on every chat event, so the bulky parts of an
    # oversized payload can be dropped without losing the notification itself.
    slim = dict(payload)
    slim.pop("attachments", None)
    metadata = dict(slim.get("metadata") or {})
    if isinstance(metadata.get("messageText"), str):
        metadata["messageText"] = metadata["messageText"][:1000]
    metadata.pop("replyTo", None)
    slim["metadata"] = metadata
    data = json.dumps({"u": int(user_id), "p": slim}, default=str, separators=(",", ":")).encode("utf-8")
    return data if len(data) <= limit else None


def _encode(user_id: int, payload: dict) -> Optional[bytes]:
    data = _encode_unsigned(user_id, payload)
    return _sign(data) if data is not None else None


def _encode_batches(user_ids: list[int], payload: dict) -> list[bytes]:
    """Round 10 (REL-B2-09): ONE signed datagram for many recipients of the same event
    ({"us": [ids], "p": payload}), split so each fits. A 300-member group message was
    300 datagrams per peer in a tight loop - more than a peer's receive buffer holds
    (Linux caps SO_RCVBUF at net.core.rmem_max, ~208-416 KB by default), so the
    overflow was dropped silently. Now it is one or a few datagrams."""
    limit = MAX_DATAGRAM_BYTES - _MAC_HEX - 1
    probe = _encode_unsigned(0, payload)  # also slims an oversized payload the same way
    if probe is None:
        return []
    body = json.loads(probe.decode("utf-8"))["p"]
    body_json = json.dumps(body, default=str, separators=(",", ":"))
    # {"us":[...],"p":<body>} - each id costs at most 21 bytes ("," + 20 digits).
    room = limit - len(body_json) - len('{"us":[],"p":}')
    per_datagram = max(1, min(2000, room // 21))
    if room < 21:
        # No room for a list: fall back to one datagram per user (old format).
        return [d for d in (_encode(uid, payload) for uid in user_ids) if d is not None]
    out = []
    for i in range(0, len(user_ids), per_datagram):
        chunk = user_ids[i:i + per_datagram]
        data = ('{"us":' + json.dumps(chunk, separators=(",", ":")) + ',"p":' + body_json + "}").encode("utf-8")
        out.append(_sign(data))
    return out


class _BusProtocol(asyncio.DatagramProtocol):
    def __init__(self, bus: "LocalNotificationBus"):
        self.bus = bus

    def datagram_received(self, data: bytes, addr) -> None:
        verified = _verify(data)
        if verified is None:
            logger.warning("Ignoring unsigned / forged notification bus datagram from %s", addr)
            return
        try:
            envelope = json.loads(verified.decode("utf-8"))
            payload = envelope["p"]
            # "us": one event for many recipients (round 10, REL-B2-09); "u": one recipient.
            user_ids = [int(uid) for uid in envelope["us"]] if "us" in envelope else [int(envelope["u"])]
        except Exception:
            logger.warning("Ignoring malformed notification bus datagram from %s", addr)
            return
        for user_id in user_ids:
            self.bus.handle_incoming(user_id, payload)

    def error_received(self, exc: Exception) -> None:
        # Windows reports ICMP "port unreachable" from a dead peer here.
        logger.debug("Notification bus socket error: %s", exc)


def _bus_rcvbuf_bytes() -> int:
    try:
        return max(256 * 1024, int(os.getenv("NOTIFICATION_BUS_RCVBUF") or 4 * 1024 * 1024))
    except ValueError:
        return 4 * 1024 * 1024


class LocalNotificationBus:
    def __init__(self) -> None:
        self.directory = _bus_directory()
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._port: Optional[int] = None
        self._port_file: Optional[Path] = None
        self._deliver: Optional[DeliverFn] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._send_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._send_socket.setblocking(False)
        self.published = 0
        self.received = 0
        self.send_failures = 0
        self.other_hosts = 0          # round 11 (ARCH-R11-03): other backend hosts seen in Redis
        self._multi_host_warned_at = 0.0

    @property
    def running(self) -> bool:
        return self._transport is not None

    async def start(self, deliver: DeliverFn) -> None:
        if self._transport is not None:
            return
        if (os.getenv("NOTIFICATION_BUS_ENABLED") or "1").strip().lower() in {"0", "false", "no", "off"}:
            logger.info("Notification bus disabled by NOTIFICATION_BUS_ENABLED")
            return
        self._deliver = deliver
        self._loop = asyncio.get_running_loop()
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not _directory_is_private(self.directory):
                logger.error("Notification bus folder %s is not private to this user - bus disabled", self.directory)
                return
            transport, _protocol = await self._loop.create_datagram_endpoint(
                lambda: _BusProtocol(self),
                local_addr=("127.0.0.1", 0),
            )
        except Exception:
            logger.exception("Notification bus failed to start; realtime stays per-worker")
            return
        self._transport = transport
        # Round 9 (REL-B2-09): a 300-member group message is 300 datagrams in a tight
        # loop; with the default receive buffer the peer worker's kernel dropped the
        # overflow silently. Ask for a 4 MB buffer (the OS may cap it).
        sock = transport.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _bus_rcvbuf_bytes())
            except OSError:
                logger.debug("Notification bus could not raise SO_RCVBUF")
        self._port = transport.get_extra_info("sockname")[1]
        self._port_file = self.directory / f"{os.getpid()}-{self._port}.port"
        self._write_port_file()
        self._heartbeat_task = self._loop.create_task(self._heartbeat(), name="notification-bus-heartbeat")
        logger.info("Notification bus listening on 127.0.0.1:%s (%s)", self._port, self.directory)
        if declared_host_count() > 1:
            self._warn_multi_host(declared_host_count(), "BACKEND_HOST_COUNT")
        await self.check_other_hosts()

    def _warn_multi_host(self, hosts: int, source: str) -> None:
        now = time.monotonic()
        if self._multi_host_warned_at and now - self._multi_host_warned_at < MULTI_HOST_WARN_EVERY_SECONDS:
            return
        self._multi_host_warned_at = now
        logger.error(MULTI_HOST_MESSAGE, hosts, source)

    async def check_other_hosts(self) -> int:
        """Announce this host in Redis and count the others (0 without Redis). Never raises."""
        try:
            from utils.cache import _client

            client = _client()
            if client is None:
                return 0
            prefix = f"rmw:realtime-hosts:{_scope_digest()}:"

            async def _count() -> int:
                await client.set(prefix + _host_identity(), "1", ex=HOST_REGISTRY_TTL_SECONDS)
                seen = set()
                async for key in client.scan_iter(match=prefix + "*", count=100):
                    seen.add(key.decode("utf-8", "replace") if isinstance(key, bytes) else str(key))
                return len(seen)

            hosts = await asyncio.wait_for(_count(), timeout=2)
        except Exception as exc:  # noqa: BLE001 - a diagnostic, never a precondition
            logger.debug("realtime host check skipped: %s", exc)
            return 0
        self.other_hosts = max(0, hosts - 1)
        if hosts > 1:
            self._warn_multi_host(hosts, "seen in Redis")
        return self.other_hosts

    async def stop(self) -> None:
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            self._heartbeat_task = None
        if self._transport:
            self._transport.close()
            self._transport = None
        if self._port_file:
            try:
                self._port_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._port_file = None

    def _write_port_file(self) -> None:
        if not self._port_file:
            return
        try:
            self._port_file.write_text(str(self._port), encoding="utf-8")
        except OSError:
            logger.warning("Notification bus could not write %s", self._port_file)

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if self._port_file and self._port_file.exists():
                try:
                    os.utime(self._port_file, None)
                except OSError:
                    pass
            else:
                self._write_port_file()
            await self.check_other_hosts()

    def _peer_ports(self) -> list[int]:
        now = time.time()
        ports = []
        try:
            entries = list(self.directory.glob("*.port"))
        except OSError:
            return ports
        for entry in entries:
            try:
                age = now - entry.stat().st_mtime
                if age > PEER_PRUNE_SECONDS:
                    entry.unlink(missing_ok=True)
                    continue
                if age > PEER_STALE_SECONDS:
                    continue
                port = int(entry.stem.rsplit("-", 1)[-1])
            except (OSError, ValueError):
                continue
            if port != self._port:
                ports.append(port)
        return ports

    def publish(self, user_id: int, payload: dict) -> int:
        """Send to every other worker. Safe to call from any thread."""
        if self._transport is None:
            return 0
        data = _encode(user_id, payload)
        if data is None:
            logger.warning("Notification for user_id=%s too large for the bus; peers skipped", user_id)
            return 0
        sent = 0
        for port in self._peer_ports():
            try:
                self._send_socket.sendto(data, ("127.0.0.1", port))
                sent += 1
            except OSError:
                self.send_failures += 1
        self.published += 1
        return sent

    def publish_many(self, items) -> int:
        """Send many (user_id, payload) events to every other worker, batching the
        recipients of an identical payload into as few datagrams as fit (round 10,
        REL-B2-09). Returns datagrams sent. Safe to call from any thread."""
        if self._transport is None:
            return 0
        groups: dict[str, tuple[dict, list[int]]] = {}
        for user_id, payload in items:
            key = json.dumps(payload, default=str, sort_keys=True, separators=(",", ":"))
            groups.setdefault(key, (payload, []))[1].append(int(user_id))
        ports = self._peer_ports()  # one folder scan per batch, not per recipient
        sent = 0
        for payload, user_ids in groups.values():
            datagrams = _encode_batches(user_ids, payload)
            if not datagrams:
                logger.warning("Notification for %s users too large for the bus; peers skipped", len(user_ids))
                continue
            for data in datagrams:
                for port in ports:
                    try:
                        self._send_socket.sendto(data, ("127.0.0.1", port))
                        sent += 1
                    except OSError:
                        self.send_failures += 1
            self.published += len(user_ids)
        return sent

    def handle_incoming(self, user_id: int, payload: dict) -> None:
        self.received += 1
        if self._deliver and self._loop:
            self._loop.create_task(self._deliver(user_id, payload))

    def status(self) -> dict:
        return {
            "running": self.running,
            "port": self._port,
            "peers": len(self._peer_ports()) if self.running else 0,
            "published": self.published,
            "received": self.received,
            "sendFailures": self.send_failures,
            "otherHosts": self.other_hosts,   # round 11 (ARCH-R11-03): must stay 0
        }


notification_bus = LocalNotificationBus()
