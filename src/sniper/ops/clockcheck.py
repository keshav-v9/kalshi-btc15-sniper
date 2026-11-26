"""Clock drift against NTP (SNTP, RFC 4330). The kill switch trips above 250 ms.

On the VM chrony keeps the clock disciplined; this is an independent check that
works anywhere (including macOS during development).
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time

NTP_EPOCH_DELTA = 2_208_988_800


def _ntp_to_unix(sec: int, frac: int) -> float:
    return sec - NTP_EPOCH_DELTA + frac / 2**32


def sntp_offset_ms(server: str = "time.google.com", timeout: float = 2.0) -> float:
    """Local clock offset in ms (positive = local clock behind server)."""
    pkt = bytearray(48)
    pkt[0] = 0x23  # LI=0, VN=4, Mode=3 (client)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t1 = time.time()
        s.sendto(bytes(pkt), (server, 123))
        data, _ = s.recvfrom(48)
        t4 = time.time()
    t2 = _ntp_to_unix(*struct.unpack("!II", data[32:40]))
    t3 = _ntp_to_unix(*struct.unpack("!II", data[40:48]))
    return ((t2 - t1) + (t3 - t4)) / 2 * 1000


async def async_offset_ms(server: str = "time.google.com") -> float | None:
    try:
        return await asyncio.to_thread(sntp_offset_ms, server)
    except OSError:
        return None
