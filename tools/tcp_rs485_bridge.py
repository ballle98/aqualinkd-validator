#!/usr/bin/env python3
"""
TCP-RS485 Bridge for Pi

Runs on a Pi with a USB-RS485 adapter. Connects the serial port to the
virtual RS485 bus over TCP.

Usage:
    python3 tcp_rs485_bridge.py \\
        --serial-port /dev/ttyUSB0 \\
        --bus-host 192.168.1.x \\
        --bus-port 5000 \\
        --node-name panel
"""

import argparse
import asyncio
import os
import sys
import tty


async def serial_reader(
    serial_fd: int, writer: asyncio.StreamWriter, stop_event: asyncio.Event
):
    """Read from serial port and forward to TCP."""
    loop = asyncio.get_running_loop()
    while not stop_event.is_set():
        try:
            # Use run_in_executor for blocking read
            payload = await loop.run_in_executor(None, os.read, serial_fd, 4096)
            if payload:
                writer.write(payload)
                await writer.drain()
            else:
                await asyncio.sleep(0.001)
        except (ConnectionError, OSError):
            break
        except asyncio.CancelledError:
            break


async def serial_writer(
    serial_fd: int, reader: asyncio.StreamReader, stop_event: asyncio.Event
):
    """Read from TCP and write to serial port."""
    while not stop_event.is_set():
        try:
            payload = await reader.read(4096)
            if not payload:
                break
            # Write to serial port
            view = memoryview(payload)
            while view:
                written = os.write(serial_fd, view)
                view = view[written:]
        except (ConnectionError, OSError):
            break
        except asyncio.CancelledError:
            break


async def main():
    parser = argparse.ArgumentParser(description="TCP-RS485 Bridge for Pi")
    parser.add_argument(
        "--serial-port", required=True, help="Serial port (e.g., /dev/ttyUSB0)"
    )
    parser.add_argument(
        "--bus-host", required=True, help="Bus server hostname/IP"
    )
    parser.add_argument(
        "--bus-port", type=int, required=True, help="Bus server port"
    )
    parser.add_argument(
        "--node-name",
        required=True,
        help="Node name (e.g., panel, handheld)",
    )
    parser.add_argument(
        "--baudrate", type=int, default=9600, help="Serial baud rate"
    )
    args = parser.parse_args()

    # Open serial port
    if not os.path.exists(args.serial_port):
        print(f"Error: Serial port {args.serial_port} does not exist", file=sys.stderr)
        return 1

    serial_fd = os.open(args.serial_port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        # Configure serial port
        import termios
        attrs = termios.tcgetattr(serial_fd)
        # Raw mode
        tty.setraw(serial_fd)
        # Set baud rate
        attrs[4] = attrs[5] = args.baudrate
        termios.tcsetattr(serial_fd, termios.TCSANOW, attrs)
        # Disable flow control
        attrs[2] &= ~termios.CRTSCTS
        termios.tcsetattr(serial_fd, termios.TCSANOW, attrs)
    except Exception as e:
        print(f"Error configuring serial port: {e}", file=sys.stderr)
        os.close(serial_fd)
        return 1

    stop_event = asyncio.Event()

    try:
        print(
            f"Connecting to bus at {args.bus_host}:{args.bus_port} "
            f"as {args.node_name}"
        )
        reader, writer = await asyncio.open_connection(args.bus_host, args.bus_port)
        print(f"Connected to bus, registering as {args.node_name}")

        # Send node name registration (simple protocol: first line is node name)
        writer.write(f"{args.node_name}\n".encode())
        await writer.drain()

        # Run readers/writers
        stop_event = asyncio.Event()
        tasks = [
            asyncio.create_task(serial_reader(serial_fd, writer, stop_event)),
            asyncio.create_task(serial_writer(serial_fd, reader, stop_event)),
        ]

        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        os.close(serial_fd)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
