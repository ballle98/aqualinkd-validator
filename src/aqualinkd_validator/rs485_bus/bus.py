from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any


class VirtualRs485BusError(RuntimeError):
    """Raised when the virtual bus cannot be created or operated."""


@dataclass(frozen=True)
class BusNode:
    """One software endpoint attached to the virtual bus."""

    name: str
    master_fd: int
    slave_path: Path
    link_path: Path


@dataclass(frozen=True)
class TcpNode:
    """A remote endpoint connected via TCP."""

    name: str
    host: str
    port: int
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter


@dataclass(frozen=True)
class BusCaptureRecord:
    """One observed transmission from a node."""

    source: str
    payload: bytes
    destinations: tuple[str, ...]
    delivered_to: tuple[str, ...]
    offset_ns: int


class VirtualRs485Bus:
    """Fan out RS485 bytes between any number of PTY-backed or TCP nodes.

    A physical RS485 bus delivers each transmitted byte to every other node.
    The hub holds the PTY master for local nodes or TCP connection for remote
    nodes, reads bytes written by the application, and forwards them to all
    other nodes. The sender does not receive a local echo.
    """

    def __init__(
        self,
        run_dir: Path,
        node_names: tuple[str, ...],
        *,
        delay_ms: float = 0.0,
        capture: bool = True,
    ) -> None:
        if len(node_names) < 2:
            raise VirtualRs485BusError("a virtual RS485 bus needs at least two nodes")
        if len(set(node_names)) != len(node_names):
            raise VirtualRs485BusError("virtual RS485 bus node names must be unique")
        if any(not name or "/" in name for name in node_names):
            raise VirtualRs485BusError(
                "virtual RS485 bus node names must be non-empty path components"
            )
        if delay_ms < 0:
            raise VirtualRs485BusError("virtual RS485 bus delay must not be negative")
        self._run_dir = run_dir.expanduser()
        self._node_names = node_names
        self._delay_seconds = delay_ms / 1000
        self._capture_enabled = capture
        self._pty_nodes: dict[str, BusNode] = {}
        self._tcp_nodes: dict[str, TcpNode] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()
        self._capture_handle: IO[str] | None = None
        self._closed = False
        self._started = False
        self._start_monotonic_ns = time.monotonic_ns()
        self._wall_start_ns = time.time_ns()
        self._delivered_bytes = 0
        self._dropped_writes = 0

    @property
    def run_dir(self) -> Path:
        return self._run_dir

    @property
    def nodes(self) -> tuple[BusNode, ...]:
        return tuple(self._pty_nodes.values())

    @property
    def tcp_nodes(self) -> tuple[TcpNode, ...]:
        return tuple(self._tcp_nodes.values())

    @property
    def all_node_names(self) -> tuple[str, ...]:
        return self._node_names

    @property
    def ready_path(self) -> Path:
        return self._run_dir / "ready.json"

    async def connect_tcp_node(self, name: str, host: str, port: int) -> None:
        """Connect a remote TCP node to the bus."""
        if name not in self._node_names:
            raise VirtualRs485BusError(f"unknown node name: {name}")
        if name in self._pty_nodes or name in self._tcp_nodes:
            raise VirtualRs485BusError(f"node {name} already connected")

        reader, writer = await asyncio.open_connection(host, port)
        tcp_node = TcpNode(
            name=name,
            host=host,
            port=port,
            reader=reader,
            writer=writer,
        )
        self._tcp_nodes[name] = tcp_node
        self._tasks.append(asyncio.get_running_loop().create_task(self._pump_tcp(tcp_node)))

    def start(self) -> None:
        """Create PTYs, publish stable links, and start the forwarding tasks."""

        if self._started:
            return
        self._run_dir.mkdir(parents=True, exist_ok=True)
        nodes_directory = self._run_dir / "nodes"
        nodes_directory.mkdir(parents=True, exist_ok=True)
        if self._capture_enabled:
            self._capture_handle = (self._run_dir / "rs485-bus.jsonl").open(
                "w",
                encoding="utf-8",
                buffering=1,
            )
        try:
            for name in self._node_names:
                master_fd, slave_fd = os.openpty()
                try:
                    tty.setraw(master_fd)
                    tty.setraw(slave_fd)
                    os.set_blocking(master_fd, False)
                    slave_path = Path(os.ttyname(slave_fd))
                except BaseException:
                    os.close(master_fd)
                    os.close(slave_fd)
                    raise
                os.close(slave_fd)
                link_path = nodes_directory / name
                link_path.unlink(missing_ok=True)
                link_path.symlink_to(slave_path)
                self._pty_nodes[name] = BusNode(
                    name=name,
                    master_fd=master_fd,
                    slave_path=slave_path,
                    link_path=link_path,
                )
            self._write_ready_file()
            self._write_json(
                self._run_dir / "bus.json",
                {
                    "schema_version": 1,
                    "nodes": self._manifest_nodes(),
                    "capture": (
                        "rs485-bus.jsonl" if self._capture_enabled else None
                    ),
                    "delay_ms": self._delay_seconds * 1000,
                    "topology": "rs485-multidrop-no-local-echo",
                    "created_at_ns": self._wall_start_ns,
                },
            )
        except BaseException:
            self.close_now()
            raise
        self._started = True
        loop = asyncio.get_running_loop()
        for node in self.nodes:
            self._tasks.append(loop.create_task(self._pump(node)))
        for tcp_node in self.tcp_nodes:
            self._tasks.append(loop.create_task(self._pump_tcp(tcp_node)))

    async def run_until_stopped(self) -> None:
        """Run until :meth:`stop` is called, then close all endpoints."""

        self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.close()

    def stop(self) -> None:
        self._stop_event.set()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.close_now()

    def close_now(self) -> None:
        if self._closed and not self._pty_nodes and not self._tcp_nodes:
            return
        self._closed = True
        self._stop_event.set()
        for node in self._pty_nodes.values():
            with contextlib.suppress(OSError):
                os.close(node.master_fd)
            with contextlib.suppress(OSError):
                node.link_path.unlink(missing_ok=True)
        self._pty_nodes.clear()
        for tcp_node in self._tcp_nodes.values():
            with contextlib.suppress(Exception):
                tcp_node.writer.close()
        self._tcp_nodes.clear()
        if self._capture_handle is not None:
            self._capture_handle.close()
            self._capture_handle = None

    async def close_tcp_nodes(self) -> None:
        """Close all TCP connections."""
        for tcp_node in self._tcp_nodes.values():
            with contextlib.suppress(Exception):
                tcp_node.writer.close()
                await tcp_node.writer.wait_closed()
        self._tcp_nodes.clear()

    async def _pump(self, source: BusNode) -> None:
        while not self._stop_event.is_set():
            try:
                payload = os.read(source.master_fd, 4096)
            except BlockingIOError:
                await asyncio.sleep(0.001)
                continue
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                await asyncio.sleep(0.001)
                continue
            if not payload:
                await asyncio.sleep(0.001)
                continue
            if self._delay_seconds:
                await asyncio.sleep(self._delay_seconds)
            await self._broadcast(source.name, payload)

    async def _pump_tcp(self, source: TcpNode) -> None:
        while not self._stop_event.is_set():
            try:
                payload = await source.reader.read(4096)
            except (ConnectionError, asyncio.CancelledError):
                break
            if not payload:
                break
            if self._delay_seconds:
                await asyncio.sleep(self._delay_seconds)
            await self._broadcast(source.name, payload)

    async def _broadcast(self, source_name: str, payload: bytes) -> None:
        """Forward payload to all other nodes (PTY and TCP)."""
        delivered_to: list[str] = []

        # Forward to PTY nodes
        for node in self.nodes:
            if node.name != source_name and await self._write_pty(node, payload):
                delivered_to.append(node.name)

        # Forward to TCP nodes
        for tcp_node in self.tcp_nodes:
            if (
                tcp_node.name != source_name
                and await self._write_tcp(tcp_node, payload)
            ):
                delivered_to.append(tcp_node.name)

        self._record(
            BusCaptureRecord(
                source=source_name,
                payload=payload,
                destinations=tuple(
                    n.name for n in self.nodes if n.name != source_name
                ) + tuple(
                    n.name for n in self.tcp_nodes if n.name != source_name
                ),
                delivered_to=tuple(delivered_to),
                offset_ns=time.monotonic_ns() - self._start_monotonic_ns,
            )
        )

    async def _write_pty(self, destination: BusNode, payload: bytes) -> bool:
        view = memoryview(payload)
        deadline = time.monotonic() + 0.25
        while view:
            try:
                written = os.write(destination.master_fd, view)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self._dropped_writes += 1
                    return False
                await asyncio.sleep(0.001)
                continue
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                self._dropped_writes += 1
                return False
            view = view[written:]
            self._delivered_bytes += written
        return True

    async def _write_tcp(self, destination: TcpNode, payload: bytes) -> bool:
        try:
            destination.writer.write(payload)
            await destination.writer.drain()
            return True
        except (ConnectionError, OSError):
            self._dropped_writes += 1
            return False

    def _record(self, record: BusCaptureRecord) -> None:
        if self._capture_handle is None:
            return
        self._capture_handle.write(
            json.dumps(
                {
                    "type": "transmission",
                    "offset_ns": record.offset_ns,
                    "source": record.source,
                    "destinations": list(record.destinations),
                    "delivered_to": list(record.delivered_to),
                    "byte_count": len(record.payload),
                    "bytes_hex": record.payload.hex(),
                },
                separators=(",", ":"),
            )
            + "\n"
        )

    def _write_ready_file(self) -> None:
        self._write_json(
            self.ready_path,
            {
                "schema_version": 1,
                "run_dir": str(self._run_dir),
                "nodes": self._manifest_nodes(),
                "capture": "rs485-bus.jsonl" if self._capture_enabled else None,
            },
        )

    def _manifest_nodes(self) -> dict[str, dict[str, str]]:
        result = {}
        for node in self._pty_nodes.values():
            result[node.name] = {
                "slave": str(node.slave_path),
                "link": str(node.link_path),
                "type": "pty",
            }
        for tcp_node in self._tcp_nodes.values():
            result[tcp_node.name] = {
                "host": tcp_node.host,
                "port": str(tcp_node.port),
                "type": "tcp",
            }
        return result

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
