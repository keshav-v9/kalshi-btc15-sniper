import orjson

from sniper.rawio import RawWriter, merge_streams, read_venue

S = 1_000_000_000


def test_roundtrip_rotation_and_verbatim_bytes(tmp_path):
    w = RawWriter(tmp_path, "coinbase")
    t0 = 1_796_000_000 * S
    msgs = [(t0 + i * 900 * S, b'{"a": 1, "b":[1,2]}') for i in range(6)]  # spans 2 hours
    for ns, raw in msgs:
        w.write(raw, ns)
    w.close()
    files = list((tmp_path / "raw" / "coinbase").rglob("*.jsonl.zst"))
    hours = {(ns // S) // 3600 for ns, _ in msgs}
    assert len(files) == len(hours) >= 2
    got = list(read_venue(tmp_path, "coinbase", "2000-01-01", "2100-01-01"))
    assert [g[0] for g in got] == [m[0] for m in msgs]
    assert orjson.loads(got[0][1]) == {"a": 1, "b": [1, 2]}


def test_torn_tail_is_tolerated(tmp_path):
    w = RawWriter(tmp_path, "k")
    w.write(b'{"x":1}', 1_796_000_000 * S)
    w.close()
    f = next((tmp_path / "raw" / "k").rglob("*.zst"))
    f.write_bytes(f.read_bytes() + b"\x28\xb5\x2f\xfd garbage")
    assert len(list(read_venue(tmp_path, "k", "2000-01-01", "2100-01-01"))) == 1


def test_merge_by_receive_time():
    a = iter([(1, b"a1"), (5, b"a5")])
    b = iter([(2, b"b2"), (5, b"b5")])
    out = list(merge_streams({"b": b, "a": a}))
    assert [(t, v) for t, v, _ in out] == [(1, "a"), (2, "b"), (5, "a"), (5, "b")]
