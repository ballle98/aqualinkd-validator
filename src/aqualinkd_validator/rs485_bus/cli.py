from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from pathlib import Path

from .bus import TcpNode, VirtualRs485Bus, VirtualRs485BusError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aqualinkd-rs485-bus",
        description=(
            "Expose a shared virtual RS485 bus as PTYs and/or TCP connections"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        required=True,
        help="directory for node links, ready.json, bus.json, and capture",
    )
    parser.add_argument(
        "--node",
        action="append",
        required=True,
        metavar="NAME",
        help="attach a named node; repeat for each endpoint",
    )
    parser.add_argument(
        "--connect-tcp",
        action="append",
        metavar="NAME:HOST:PORT",
        help=(
            "connect a named node to remote TCP host:port "
            "(e.g., panel:192.168.1.100:5000)"
        ),
    )
    parser.add_argument(
        "--listen-tcp",
        action="append",
        metavar="NAME:PORT",
        help="listen for incoming TCP connection for a named node (e.g., panel:5000)",
    )
    parser.add_argument(
        "--delay-ms",
        type=_nonnegative_float,
        default=0.0,
        help="delay every forwarded transmission",
    )
    parser.add_argument(
        "--no-capture",
        action="store_true",
        help="do not write rs485-bus.jsonl",
    )
    parser.add_argument(
        "--duration",
        type=_positive_float,
        help="stop after this many seconds (default: run until signalled)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        bus = VirtualRs485Bus(
            args.run_dir,
            tuple(args.node),
            delay_ms=args.delay_ms,
            capture=not args.no_capture,
        )
    except VirtualRs485BusError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    # Parse TCP connection args
    tcp_connections: list[tuple[str, str, int]] = []
    if args.connect_tcp:
        for spec in args.connect_tcp:
            try:
                name, host_port = spec.split(":", 1)
                host, port = host_port.split(":")
                tcp_connections.append((name, host, int(port)))
            except ValueError:
                print(
                    f"error: invalid --connect-tcp format: {spec} "
                    "(expected NAME:HOST:PORT)",
                    file=sys.stderr,
                )
                return 2

    tcp_listeners: list[tuple[str, int]] = []
    if args.listen_tcp:
        for spec in args.listen_tcp:
            try:
                name, port = spec.split(":")
                tcp_listeners.append((name, int(port)))
            except ValueError:
                print(
                    f"error: invalid --listen-tcp format: {spec} "
                    "(expected NAME:PORT)",
                    file=sys.stderr,
                )
                return 2

    try:
        asyncio.run(_run(bus, args.duration, tcp_connections, tcp_listeners))
    except KeyboardInterrupt:
        return 130
    except VirtualRs485BusError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


async def _run(
    bus: VirtualRs485Bus,
    duration_seconds: float | None,
    tcp_connections: list[tuple[str, str, int]],
    tcp_listeners: list[tuple[str, int]],
) -> None:
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):
        loop.add_signal_handler(signal.SIGINT, bus.stop)
        loop.add_signal_handler(signal.SIGTERM, bus.stop)

    # Connect to remote TCP endpoints
    for name, host, port in tcp_connections:
        try:
            await bus.connect_tcp_node(name, host, port)
            print(f"Connected {name} to {host}:{port}")
        except VirtualRs485BusError as error:
            print(f"error: failed to connect {name}: {error}", file=sys.stderr)

    # Start TCP listeners for incoming connections
    listener_tasks: list[asyncio.Task[None]] = []
    for name, port in tcp_listeners:
        task = loop.create_task(_accept_tcp_connections(bus, name, port))
        listener_tasks.append(task)

    async def stop_after_duration() -> None:
        assert duration_seconds is not None
        await asyncio.sleep(duration_seconds)
        bus.stop()

    duration_task: asyncio.Task[None] | None = None
    bus.start()
    if duration_seconds is not None:
        duration_task = loop.create_task(stop_after_duration())
    try:
        await bus.run_until_stopped()
    finally:
        for task in listener_tasks:
            task.cancel()
        if duration_task is not None:
            duration_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await duration_task
        await bus.close_tcp_nodes()


async def _accept_tcp_connections(bus: VirtualRs485Bus, name: str, port: int) -> None:
    """Accept incoming TCP connections for a node."""
    server = await asyncio.start_server(
        lambda r, w: _handle_tcp_connection(bus, name, r, w),
        "0.0.0.0",
        port,
    )
    print(f"Listening for {name} on port {port}")
    async with server:
        await server.serve_forever()


async def _handle_tcp_connection(
    bus: VirtualRs485Bus,
    name: str,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Handle an incoming TCP connection for a node."""
    if name in bus._tcp_nodes:
        print(f"Node {name} already has a TCP connection, rejecting new one")
        writer.close()
        await writer.wait_closed()
        return
    tcp_node = TcpNode(name=name, host="remote", port=0, reader=reader, writer=writer)
    bus._tcp_nodes[name] = tcp_node
    await bus._pump_tcp(tcp_node)


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _nonnegative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return parsed
