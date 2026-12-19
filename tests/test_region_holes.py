"""Exact import of repeated free-copper hole rings and parser fallbacks."""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
from altium_monkey.altium_record_pcb__region import AltiumPcbRegion
from altium_monkey.altium_record_pcb__shapebased_region import AltiumPcbShapeBasedRegion

from fypa.altium._region_holes import (
    PackedHoles,
    _RegionStreams,
    _RetryOriginal,
    _split_stream,
    read_pcbdoc,
)
from fypa.altium.extract import _extract_regions, _extract_shape_based_regions


def _count(n):
    return struct.pack("<I", n)


def _record(shape, *, n_holes=9, component=65535, repeat=1):
    header = struct.pack("<BBBHHH5xH2x", 1, 4, 0, 7, 65535, component, n_holes)
    properties = b"|KIND=0|ISBOARDCUTOUT=FALSE|"
    coords = [(100, 200), (200, 200), (150, 400), (100, 200)]
    if shape:
        outline = _count(3) + b"".join(
            struct.pack("<Biiiiidd", i == 0, x, y, 150, 200, 50, 180.0, 360.0)
            for i, (x, y) in enumerate(coords))
    else:
        outline = _count(4) + b"".join(struct.pack("<dd", *xy) for xy in coords)
    holes = []
    for i in range(n_holes):
        # Repeated and distinct holes, with different sizes and fractional
        # raw coordinates. Do not round or weld vertices on import.
        coords = [(104.25, 202), (106, 206.125), (104, 205)] * repeat
        if i % 2:
            coords.append((102.75, 203))
        coords.append(coords[0])
        holes.append(_count(len(coords)) + b"".join(struct.pack("<dd", *p) for p in coords))
    payload = header + _count(len(properties)) + properties + outline + b"".join(holes)
    return b"\x0b" + _count(len(payload)) + payload


def _read(raw, shape):
    doc = SimpleNamespace(regions=[], shapebased_regions=[])
    records = doc.shapebased_regions if shape else doc.regions
    cls = AltiumPcbShapeBasedRegion if shape else AltiumPcbRegion
    i = 0
    while i < len(raw):
        region = cls()
        i += region.parse_from_binary(raw, i)
        records.append(region)
    assert i == len(raw)
    return doc, records


@pytest.mark.parametrize("shape", [False, True])
def test_real_record_reader_sees_original_order_and_exact_points(shape):
    name = "ShapeBasedRegions6/Data" if shape else "Regions6/Data"
    raw = (_record(shape, n_holes=1) + _record(shape, repeat=650)
           + _record(shape, component=5) + _record(shape))
    ole = SimpleNamespace(openstream=lambda path: raw,
                          openstream_lossy=lambda path: (raw, None))
    streams = _RegionStreams(ole)
    compact = streams.openstream(name.split("/"))
    assert len(compact) < len(raw) // 2
    assert streams.openstream_lossy(name) == (compact, None)
    assert streams.openstream("Unrelated/Data") is raw
    doc, records = _read(compact, shape)
    streams.attach(doc)
    original, full_records = _read(raw, shape)
    assert [r._raw_binary for r in records] == [r._raw_binary for r in full_records]
    assert [isinstance(r.hole_vertices, PackedHoles) for r in records] == [
        False, True, False, True,
    ]
    # A parser pass that requests vertex objects still sees the right values.
    actual = records[1].hole_vertices
    expected = full_records[1].hole_vertices
    for a, b in zip(actual[:2], expected[:2], strict=True):
        assert [vars(v) for v in a] == [vars(v) for v in b]
    read = _extract_shape_based_regions if shape else _extract_regions
    for ox, oy in [(11.0123, -5.789), (0.0, 0.0)]:
        converted = read(doc, ox, oy)
        assert converted == read(original, ox, oy)
        holes = converted[1].holes
        assert holes[0] is holes[2]
        assert holes[0] != holes[1]


@pytest.mark.parametrize("shape", [False, True])
def test_ambiguous_and_truncated_streams_stay_with_original_parser(shape):
    raw = _record(shape)
    for bad in (
        raw[:-1], raw + b"x", b"\x0a" + raw[1:],
        raw[:23] + _count(2**32 - 1) + raw[27:],
        raw[:19] + b"\xff\xff" + raw[21:],
        _record(shape, n_holes=2), _record(shape, component=0),
    ):
        assert _split_stream(bad, shape) is None
    for k in range(len(raw)):
        assert _split_stream(raw[:k], shape) is None
    damaged = _record(shape, repeat=650)
    streams = _RegionStreams(SimpleNamespace(openstream_lossy=lambda path: (damaged, "loop")))
    assert streams.openstream_lossy("Regions6/Data") == (damaged, "loop")


def test_parser_skipping_a_record_retries_the_whole_board():
    raw = _record(False, repeat=650)
    streams = _RegionStreams(SimpleNamespace(openstream=lambda path: raw))
    compact = streams.openstream("Regions6/Data")
    doc, records = _read(compact, False)
    records[0]._raw_binary = b"different record"
    with pytest.raises(_RetryOriginal):
        streams.attach(doc)
    records.clear()
    with pytest.raises(_RetryOriginal):
        streams.attach(doc)


def test_new_reader_versions_use_ordinary_board_class(monkeypatch, tmp_path):
    import altium_monkey
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    monkeypatch.setattr(altium_monkey, "__version__", "future")
    monkeypatch.setattr(AltiumPcbDoc, "from_file", classmethod(lambda cls, path: cls))
    assert read_pcbdoc(tmp_path / "unopened.PcbDoc") is AltiumPcbDoc


# --- Write-back state skipped by the read-only reader --------------------------

_SANDBOX_BOARD = (Path(__file__).resolve().parents[1]
                  / "ExampleDesigns" / "Sandbox" / "Sandbox.PcbDoc")


def test_read_only_board_skips_write_back_state():
    from altium_monkey._pcb_component_body_pairs import PcbComponentBodyCompanionError

    pcb = read_pcbdoc(_SANDBOX_BOARD)
    records = [*pcb.pads, *pcb.tracks, *pcb.vias, *pcb.regions, *pcb.shapebased_regions]
    assert records
    # No signature was computed during the read ...
    assert all(r._raw_binary_signature is None for r in records)
    # ... and the methods are the reader's own again afterwards.
    assert pcb.pads[0]._state_signature() is not None
    assert pcb.tracks[0]._state_signature() is not None
    assert pcb._source_shapebased_regions_rewrite_safe is False
    assert pcb._source_counted_section_counts == {}
    if pcb.component_bodies:
        with pytest.raises(PcbComponentBodyCompanionError):
            pcb.component_body_companion_index(0)


def test_skip_applies_only_to_the_reading_thread():
    import threading

    from fypa.altium import _region_holes as RH

    pcb = read_pcbdoc(_SANDBOX_BOARD)
    pad = pcb.pads[0]
    seen = {}
    RH._reading.active = True
    try:
        assert pad._state_signature() is None
        worker = threading.Thread(target=lambda: seen.update(sig=pad._state_signature()))
        worker.start()
        worker.join()
    finally:
        RH._reading.active = False
    assert seen["sig"] is not None
    assert pad._state_signature() == seen["sig"]


def test_extraction_equals_the_unmodified_reader():
    """Every extracted field is the same as from the reader's own class."""
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    from fypa.altium.extract import _extract_pcb_fields

    project = _SANDBOX_BOARD.with_suffix(".PrjPcb")
    fast = _extract_pcb_fields(read_pcbdoc(_SANDBOX_BOARD), project)
    plain = _extract_pcb_fields(AltiumPcbDoc.from_file(_SANDBOX_BOARD), project)
    assert fast.keys() == plain.keys()
    for key in plain:
        assert fast[key] == plain[key], key


def test_a_missing_reader_method_installs_nothing(monkeypatch):
    from fypa.altium import _region_holes as RH

    monkeypatch.setattr(RH, "_installed", False)
    monkeypatch.setattr(RH, "_SIGNATURES", RH._SIGNATURES + (
        ("altium_record_pcb__pad", "AltiumPcbPad", "_no_such_signature"),))
    assert not RH._install_signature_skips()
    pcb = read_pcbdoc(_SANDBOX_BOARD)
    # The ordinary read: signatures and the rewrite proof are computed.
    assert pcb.pads[0]._raw_binary_signature is not None
    assert pcb._source_counted_section_counts
