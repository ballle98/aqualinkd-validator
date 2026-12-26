from __future__ import annotations

import asyncio
import json
import os
import select
import tempfile
import tty
import unittest
from pathlib import Path

from aqualinkd_validator.rs485_bus import VirtualRs485Bus, VirtualRs485BusError


class VirtualRs485BusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._temporary.name) / "bus"
        self.bus: VirtualRs485Bus | None = None
        self._fds: list[int] = []

    async def asyncTearDown(self) -> None:
        for fd in self._fds:
            os.close(fd)
        if self.bus is not None:
            await self.bus.close()
        self._temporary.cleanup()

    async def _start(self, *nodes: str) -> VirtualRs485Bus:
        self.bus = VirtualRs485Bus(self.run_dir, nodes)
        self.bus.start()
        return self.bus

    def _open(self, name: str) -> int:
        assert self.bus is not None
        node = next(node for node in self.bus.nodes if node.name == name)
        fd = os.open(node.link_path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(fd)
        self._fds.append(fd)
        return fd

    async def _read_exact(self, fd: int, expected: bytes) -> bytes:
        received = bytearray()
        deadline = asyncio.get_running_loop().time() + 2.0
        while len(received) < len(expected):
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(
                    f"timed out waiting for {expected!r}; received {bytes(received)!r}"
                )
            ready, _, _ = select.select([fd], [], [], 0.05)
            if ready:
                received.extend(os.read(fd, 4096))
            else:
                await asyncio.sleep(0.01)
        return bytes(received)

    async def test_fanout_reaches_every_other_node_and_not_sender(self) -> None:
        await self._start("panel", "aqd", "handheld")
        panel_fd = self._open("panel")
        aqd_fd = self._open("aqd")
        handheld_fd = self._open("handheld")

        os.write(panel_fd, b"\x10\x02hello\x10\x03")

        self.assertEqual(
            await self._read_exact(aqd_fd, b"\x10\x02hello\x10\x03"),
            b"\x10\x02hello\x10\x03",
        )
        self.assertEqual(
            await self._read_exact(handheld_fd, b"\x10\x02hello\x10\x03"),
            b"\x10\x02hello\x10\x03",
        )
        ready, _, _ = select.select([panel_fd], [], [], 0.2)
        self.assertEqual(ready, [])

        await asyncio.sleep(0.05)
        records = [
            json.loads(line)
            for line in (self.run_dir / "rs485-bus.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertEqual(records[0]["source"], "panel")
        self.assertEqual(
            set(records[0]["delivered_to"]),
            {"aqd", "handheld"},
        )

    async def test_ready_file_links_are_character_devices(self) -> None:
        bus = await self._start("panel", "aqd")
        ready = json.loads(bus.ready_path.read_text(encoding="utf-8"))
        self.assertEqual(set(ready["nodes"]), {"panel", "aqd"})
        for name in ("panel", "aqd"):
            link = self.run_dir / "nodes" / name
            self.assertTrue(link.is_symlink())
            self.assertTrue(Path(os.path.realpath(link)).is_char_device())
            self.assertEqual(
                ready["nodes"][name]["slave"],
                os.path.realpath(link),
            )

    async def test_close_removes_links(self) -> None:
        bus = await self._start("panel", "aqd")
        links = [self.run_dir / "nodes" / name for name in ("panel", "aqd")]
        await bus.close()
        self.assertFalse(any(link.exists() or link.is_symlink() for link in links))

    def test_rejects_duplicate_or_single_node(self) -> None:
        with self.assertRaises(VirtualRs485BusError):
            VirtualRs485Bus(self.run_dir, ("panel",))
        with self.assertRaises(VirtualRs485BusError):
            VirtualRs485Bus(self.run_dir, ("panel", "panel"))
