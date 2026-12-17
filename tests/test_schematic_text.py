"""Differential checks for bounded plain-text schematic reader shortcuts."""

from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path

import altium_monkey
import pytest

from fypa.altium import _schematic_worker as worker


def _payloads():
    rng = random.Random(2071)

    def chars(symbols, count):
        return bytes(rng.choices(symbols, k=rng.randrange(count + 1)))

    for data in (
        b"", b"|", b"||", b"|||", b"|X=", b"X=0|Y=1|", b"X|Y=1|", b"=X=1",
        b"|%UTF8%A=\xc3\xa0|a=abc", b"%Utf8%X=abc", b"|key=3|KEY=4",
        b"|A=1|=b|B= 2\r  ", b"|a=1\x00b=abc |hello=\x0babc \r",
        b"|%UTF8%A=foo|%UTF8%A=xyz|x=1", b"abc===|x=foo \x1a",
        b"%UTF8%a=\xff", b"|RECORD=31|OWNERPARTID=-1|X=0|x=3|",
        b"|Name=first|NAME=second|name=third", b"|%UTF8%A=|A=b|\0",
        b"LOCATION.X=200|LOCATION.Y=100|LOCATION.X_FRAC=0|",
        bytes(range(256)), bytes(range(128)), bytes(range(32)), b"\x8e\x8e",
    ):
        for suffix in (b"", b"\0", b"\x81"):
            yield data + suffix
    for i in range(400):
        alphabet = rng.choice((b"ABCDabcd|_-=011992\x00\t\r ",
                               b"ABC|\x90\x8e\xff\xa0=\x00\t1234",
                               b"NameLocationX=Y_\n .1324"))
        if i % 3 == 0:
            raw = chars(alphabet, 128)
        else:
            groups = [
                chars(alphabet, 10) + b"=" + chars(alphabet, 30)
                for _ in range(rng.randrange(1, 10))
            ]
            raw = (rng.choice((b"", b"|")) + b"|".join(groups)
                   + rng.choice((b"", b"|", b"||")))
        yield raw + bytes([rng.randrange(256)])


def _result(decoder, payload, legacy):
    try:
        obj = decoder(payload)
        if legacy:
            return type(obj), obj
        return type(obj), list(obj.items()), obj.read_patch
    except Exception as exc:
        return type(exc), str(exc)


@pytest.fixture
def reader():
    if altium_monkey.__version__ == "2026.8.1":
        return import_module("altium_monkey.altium_utilities"), "decode_byte_array"
    if altium_monkey.__version__ == "2026.11.26":
        return import_module("altium_monkey.altium_schlib_container"), "_decode_text_record"
    pytest.skip("Only the source-verified releases qualify")


def test_same_fields_order_read_patch_and_exceptions(reader):
    module, name = reader
    original = getattr(module, name)
    legacy = name == "decode_byte_array"
    with worker._worker_indexes():
        accelerated = getattr(module, name)
        assert accelerated is not original
        for payload in _payloads():
            assert _result(accelerated, payload, legacy) == _result(original, payload, legacy), payload
    assert getattr(module, name) is original


def test_dispatch_does_not_assume_foreign_or_damaged_bytes(reader, monkeypatch):
    module, name = reader
    legacy = name == "decode_byte_array"
    original = getattr(module, name)
    calls = []

    def record(payload):
        calls.append(payload)
        return original(payload)

    if legacy:
        read = worker._legacy_ascii(record)
        inputs = [b"\x8e\x8e", b"\x8e", b"\xa6", b"%UTF8%A=\xff", bytearray(b"a=b")]
    else:
        monkeypatch.setattr(module, name, record)
        read = worker._ordinary_records(module)
        inputs = [b"|=a|x=b\0", b"|a\t|z=2\0", b"|a=x||b=y\0", b"|%UTF8%A=a\0",
                  b"|a=\x81\0", bytearray(b"a=b")]
    direct = b"|NAME=x|name=y|RECORD=1|LOCATION.X=200\0"
    assert _result(read, direct, legacy) == _result(original, direct, legacy)
    assert calls == []
    for data in inputs:
        assert _result(read, data, legacy) == _result(original, data, legacy)
    assert calls == inputs


def test_unknown_or_modified_reader_uses_existing_parser(reader, monkeypatch, tmp_path):
    module, name = reader
    original = getattr(module, name)
    variant = Path(tmp_path) / "modified.py"
    variant.write_text("def modified(): pass", encoding="ascii")
    for path in (None, str(tmp_path / "missing.py"), str(variant)):
        monkeypatch.setattr(module, "__file__", path)
        with worker._worker_indexes():
            assert getattr(module, name) is original
    monkeypatch.setattr(altium_monkey, "__version__", "future")
    with worker._worker_indexes():
        assert getattr(module, name) is original
