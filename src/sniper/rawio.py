"""Raw capture files: ``data/raw/{venue}/{YYYY-MM-DD}/{HH}.jsonl.zst``.

Each line is ``{"recv_ts_ns": <int>, "msg": <raw message exactly as received>}``.
The raw bytes are spliced in verbatim, so parser bugs can be fixed later without
re-recording. Each flush closes a zstd frame, so a crash loses at most the
unflushed second and every file stays readable.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import orjson
import zstandard

FLUSH_EVERY_NS = 1_000_000_000


def raw_path(base: Path, venue: str, recv_ns: int) -> Path:
    d = datetime.fromtimestamp(recv_ns / 1e9, tz=UTC)
    return base / "raw" / venue / d.strftime("%Y-%m-%d") / f"{d.strftime('%H')}.jsonl.zst"


class RawWriter:
    def __init__(self, data_dir: str | Path, venue: str, level: int = 3) -> None:
        self.base = Path(data_dir)
        self.venue = venue
        self.cctx = zstandard.ZstdCompressor(level=level)
        self._path: Path | None = None
        self._fh = None
        self._zw = None
        self._last_flush = 0
        self.lines = 0

    def _open(self, path: Path) -> None:
        self.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("ab")
        self._zw = self.cctx.stream_writer(self._fh, closefd=False)
        self._path = path

    def write(self, raw: bytes, recv_ns: int) -> None:
        path = raw_path(self.base, self.venue, recv_ns)
        if path != self._path:
            self._open(path)
        line = b'{"recv_ts_ns":%d,"msg":%s}\n' % (recv_ns, raw.strip())
        self._zw.write(line)
        self.lines += 1
        if recv_ns - self._last_flush >= FLUSH_EVERY_NS:
            self.flush()
            self._last_flush = recv_ns

    def write_obj(self, obj: dict, recv_ns: int) -> None:
        self.write(orjson.dumps(obj), recv_ns)

    def flush(self) -> None:
        if self._zw is not None:
            self._zw.flush(zstandard.FLUSH_FRAME)
            self._fh.flush()

    def close(self) -> None:
        if self._zw is not None:
            self.flush()
            self._zw.close()
            self._fh.close()
        self._zw = self._fh = self._path = None


def read_raw_file(path: Path) -> Iterator[tuple[int, bytes]]:
    """Yield (recv_ts_ns, raw message bytes) from one file, tolerating a torn tail."""
    dctx = zstandard.ZstdDecompressor()
    data = path.read_bytes()
    buf = b""
    # Decode frame by frame so a torn final frame (crash mid-write) only loses itself.
    while data:
        dobj = dctx.decompressobj()
        try:
            chunk = dobj.decompress(data)
        except zstandard.ZstdError:
            break
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for ln in lines:
            if not ln:
                continue
            try:
                obj = orjson.loads(ln)
            except orjson.JSONDecodeError:
                continue
            yield obj["recv_ts_ns"], orjson.dumps(obj["msg"])
        if not dobj.eof:
            break
        data = dobj.unused_data


def venue_files(data_dir: str | Path, venue: str, start: str, end: str) -> list[Path]:
    """Files for ``venue`` with dates in [start, end] (YYYY-MM-DD), in time order."""
    root = Path(data_dir) / "raw" / venue
    if not root.exists():
        return []
    return sorted(p for d in sorted(root.iterdir()) if start <= d.name <= end for p in sorted(d.glob("*.jsonl.zst")))


def read_venue(data_dir: str | Path, venue: str, start: str, end: str) -> Iterator[tuple[int, bytes]]:
    for p in venue_files(data_dir, venue, start, end):
        yield from read_raw_file(p)


def merge_streams(streams: dict[str, Iterator[tuple[int, bytes]]]) -> Iterator[tuple[int, str, bytes]]:
    """Merge per-venue streams by receive time -> (recv_ts_ns, venue, raw). Ties break by venue name."""
    def tagged(name: str, it: Iterator[tuple[int, bytes]]):
        for i, (ts, raw) in enumerate(it):
            yield ts, name, i, raw

    for ts, name, _i, raw in heapq.merge(*(tagged(n, s) for n, s in sorted(streams.items()))):
        yield ts, name, raw
