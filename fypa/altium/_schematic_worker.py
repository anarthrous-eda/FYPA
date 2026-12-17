"""Overlap an expensive cold schematic parse with reading its PCB.

Only the compact FYPA schematic fields cross the pipe. The full schematic
model, parser state and its temporary indexes die with the private worker.
The parent alone owns cache writes. If the worker cannot start, the model
cannot be pickled, or a parse fails, retry the ordinary reader in process.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextvars import ContextVar
from dataclasses import replace
from functools import lru_cache
from importlib import import_module
from pathlib import Path

log = logging.getLogger(__name__)
_cancel: ContextVar[Callable[[], bool] | None] = ContextVar("load_cancel", default=None)
_protect: ContextVar[Callable[[bool], None] | None] = ContextVar("load_protect", default=None)


@contextlib.contextmanager
def cancellable_import(cancelled: Callable[[], bool],
                       protect: Callable[[bool], None] | None = None):
    """Allow the current GUI load to unwind with its worker, without importing Qt."""
    token = _cancel.set(cancelled)
    guard = _protect.set(protect)
    try:
        yield
    finally:
        _protect.reset(guard)
        _cancel.reset(token)


def check_cancelled() -> None:
    test = _cancel.get()
    if test is not None and test():
        raise CancelledError


def _index_annotations(compiler):
    """Narrow lookup to IDs with the same final path component.

    The reader first checks exact matches, then suffixes starting at a
    backslash. Both necessarily end with this component. Delegate both tests
    to the original implementation, retaining order, used-row exclusions and
    ambiguity diagnostics. One immutable AnnotationFile per project.
    """
    original = compiler._find_designator_annotation
    normalize = compiler._normalized_unique_id_path
    active = None
    by_leaf = {}

    def leaf(path):
        return normalize(path).rstrip("\\").rpartition("\\")[2]

    def find(source_unique_id_path, annotation, **kwargs):
        nonlocal active, by_leaf
        if not source_unique_id_path or len(annotation.designators) < 16:
            return original(source_unique_id_path, annotation, **kwargs)
        if annotation is not active:
            groups = {}
            for row in annotation.designators:
                groups.setdefault(leaf(row.unique_id_path), []).append(row)
            by_leaf = {k: replace(annotation, designators=tuple(rows))
                       for k, rows in groups.items()}
            active = annotation
        subset = by_leaf.get(leaf(source_unique_id_path))
        if subset is None:
            return None, "", None
        return original(source_unique_id_path, subset, **kwargs)

    return find


def _ordered_net_items(original, geometry):
    """Select possible coincident pairs, keeping the reader's test and order."""
    def join(self, items, connected, uf):
        width = self.internal_tolerance
        if len(items) < 24 or type(width) is not int or width < 0:
            return original(self, items, connected, uf)
        # Full signed integer coordinates include fractions. A pair within
        # width on both axes occupies the same or neighbouring grid cells.
        grid = {}
        cells = []
        for i, item in enumerate(items):
            x, y = geometry._composed_point(geometry._StoredPoint(item[0]))
            key = x // (width + 1), y // (width + 1)
            grid.setdefault(key, []).append(i)
            cells.append(key)
        offsets = (-1, 0, 1) if width else (0,)
        for i, (x, y) in enumerate(cells):
            candidates = (j for dx in offsets for dy in offsets
                          for j in grid.get((x + dx, y + dy), ()) if j > i)
            for j in sorted(candidates):
                a, b = items[i][0], items[j][0]
                if geometry.precise_points_connected(a, b, width):
                    uf.union(a, b)
                    connected[i] = connected[j] = True
    return join


def _matching_sources(names, expected) -> bool:
    """The private helpers below depend on the reviewed reader sources."""
    import hashlib

    try:
        digest = hashlib.sha256()
        for name in names:
            module = import_module("altium_monkey." + name)
            file = module.__file__
            if file is None or not file.endswith(".py"):
                return False
            digest.update(Path(file).read_bytes().replace(b"\r\n", b"\n"))
            digest.update(b"\0")
        return digest.hexdigest() == expected
    except (ImportError, OSError, AttributeError, TypeError, ValueError):
        # A frozen build without sources or a local parser variant.
        return False


def _known_compiler() -> bool:
    return _matching_sources(
        ("altium_design", "_compiler_source", "altium_design_compiler",
         "altium_compiled_design_support", "altium_netlist_wire_connectivity",
         "altium_netlist_single_sheet", "altium_netlist_model", "altium_schdoc",
         "_harness_definitions", "altium_record_sch__signal_harness",
         "altium_record_sch__bus", "altium_record_sch__wire", "altium_record_types"),
        "b67185c02dd46b18b0e7502e5a30bc3396d211e6c2d307ee5cddd6c9b380a26a"
    )


def _ordinary_records(reader):
    """Read simple ASCII fields using the library's own field and patch rules.

    One bar must separate each named pair. Multiple bars, sidecars, empty
    names, missing equals signs and non-ASCII records stay with the parser.
    """
    original = reader._decode_text_record

    def decode(payload):
        if type(payload) is not bytes:
            return original(payload)
        body = reader._text_record_body(payload)
        if not body.isascii() or b"||" in body or b"%UTF8%" in body:
            return original(payload)
        record = reader.SchematicRecord()
        folded = {}
        text = body.decode("ascii").removeprefix("|").removesuffix("|")
        for field in text.split("|"):
            key, sep, value = field.partition("=")
            if not key or not sep:
                return original(payload)
            reader.add_schematic_record_field(record, folded, key, value)
        reader.set_schematic_read_patch(record, body)
        return record

    return decode


def _legacy_ascii(original):
    """ASCII bytes have identical Windows-1252 and UTF-8 spellings."""
    def decode(byte_array):
        if type(byte_array) is bytes and byte_array.isascii():
            return byte_array.decode("ascii")
        return original(byte_array)
    return decode


def _text_indexes(use, version):
    if version == "2026.11.26" and _matching_sources(
            ("altium_schlib_container", "altium_utilities"),
            "d9efaa219bae84d62c5f31f50d7b87ecd1fc8fe703209a82355659a58b6a5e6b"):
        reader = import_module("altium_monkey.altium_schlib_container")
        use(reader, "_decode_text_record", _ordinary_records(reader))
    if version == "2026.8.1" and _matching_sources(
            ("altium_utilities",),
            "363625b841fe1ab70e8b48b95932b89fbce8f6207d8ca83c9222728b3810065a"):
        helpers = import_module("altium_monkey.altium_utilities")
        use(helpers, "decode_byte_array", _legacy_ascii(helpers.decode_byte_array))


def _wire_networks(original):
    """Build a sheet's wire index once for the compiler's adjacent passes."""
    from copy import copy

    load = lru_cache(4)(original)

    def lookup(schdoc):
        graph, index, by_wire, by_root = load(schdoc)
        # Only geometry searches use the index. Each consumer must own its
        # component roots because find() itself performs path compression.
        fresh = copy(graph)
        fresh._parent = graph._parent.copy()
        return fresh, index, by_wire.copy(), by_root.copy()

    return lookup


def _compiler_indexes(use, compiler, support):
    """Reuse immutable projections within this single read-only project."""
    if not _known_compiler():
        return
    source = import_module("altium_monkey._compiler_source")
    geometry = import_module("altium_monkey.altium_netlist_wire_connectivity")
    sheet = import_module("altium_monkey.altium_netlist_single_sheet")
    cls = sheet.AltiumNetlistSingleSheetCompiler
    use(cls, "_union_coincident_net_items",
        _ordered_net_items(getattr(cls, "_union_coincident_net_items"), geometry))
    use(source, "_compiler_document_source", lru_cache(128)(source._compiler_document_source))
    use(compiler, "_project_harness_definition_candidates",
        lru_cache(128)(compiler._project_harness_definition_candidates))
    use(compiler, "_wire_network_maps", _wire_networks(compiler._wire_network_maps))
    points = support._signal_harness_points
    fixed = lru_cache(8192)(points)
    use(support, "_signal_harness_points", fixed)
    if getattr(compiler, "_signal_harness_points", None) is points:
        use(compiler, "_signal_harness_points", fixed)
    original = support._connected_signal_harness_indexes

    @lru_cache(8192)
    def query(rows, points, tolerance):
        return tuple(original(list(rows), points, tolerance))

    def connected(harnesses, connector_points, internal_tolerance=0):
        if len(harnesses) > 128 or len(connector_points) > 8:
            return original(harnesses, connector_points, internal_tolerance)
        # Harness objects use identity equality. The key includes their
        # order and the full connector coordinates and tolerance.
        return list(query(tuple(harnesses), connector_points, internal_tolerance))

    use(support, "_connected_signal_harness_indexes", connected)
    if getattr(compiler, "_connected_signal_harness_indexes", None) is original:
        use(compiler, "_connected_signal_harness_indexes", connected)


@contextlib.contextmanager
def _worker_indexes():
    """Temporary, version-specific reader accelerators in the child only."""
    import altium_monkey

    version = getattr(altium_monkey, "__version__", None)
    enabled = set()
    with contextlib.ExitStack() as restore:
        def use(module, name, value):
            enabled.add(name)
            restore.callback(setattr, module, name, getattr(module, name))
            setattr(module, name, value)

        if version in {"2026.8.1", "2026.11.26"}:
            _text_indexes(use, version)
            compiler = import_module("altium_monkey.altium_design_compiler")
            use(compiler, "_find_designator_annotation", _index_annotations(compiler))
        if version == "2026.11.26":
            # Repeated harness checks have immutable input tuples of full
            # integer coordinates. Include tolerance in the key, no rounding.
            support = import_module("altium_monkey.altium_compiled_design_support")
            predicate = support._point_on_signal_harness_points
            use(support, "_point_on_signal_harness_points", lru_cache(65536)(predicate))
            # Pin text contains the same small integers hundreds of thousands
            # of times. Retain the reader's exact number grammar and bounds.
            serializer = import_module("altium_monkey.altium_serializer")
            pin = import_module("altium_monkey.altium_record_sch__pin")
            parse = getattr(serializer, "try_parse_dotnet_integer")
            cached = lru_cache(16384)(parse)

            def parse_integer(value, minimum, maximum):
                if type(value) is str and len(value) <= 32:
                    return cached(value, minimum, maximum)
                return parse(value, minimum, maximum)

            use(serializer, "try_parse_dotnet_integer", parse_integer)
            use(pin, "try_parse_dotnet_integer", parse_integer)
            _compiler_indexes(use, compiler, support)
        yield f"Reader {version} indexes: {', '.join(sorted(enabled)) or 'none'}"


def _read_schematic(output, project, need_header):
    """Spawn entry point. Forward warnings to the parent's log."""
    from fypa.altium import extract

    notices = []

    class _Notices(logging.Handler):
        def emit(self, record):
            notices.append((record.name, record.levelno, record.getMessage()))

    handler = _Notices(logging.WARNING)
    logging.getLogger().addHandler(handler)
    try:
        from altium_monkey import AltiumDesign
        with extract.paused_gc(), _worker_indexes() as indexes:
            notices.append((__name__, logging.DEBUG, indexes))
            design = AltiumDesign.from_prjpcb(str(project))
            fields = extract._extract_sch_fields(design, project)
            if design.schdocs and fields["compiled_netlist"] is None:
                raise RuntimeError("No compiled netlist")
            header = extract._schematic_header(project, design) if need_header else None
            output.send((fields, header, notices))
    except Exception as exc:
        # Retry in the parent, which reports the normal error if it persists.
        # A cancellation or PCB error may already have closed the pipe.
        with contextlib.suppress(OSError, EOFError):
            output.send(f"{type(exc).__name__}: {exc}")
    finally:
        logging.getLogger().removeHandler(handler)
        output.close()


def _can_spawn(board: Path) -> bool:
    import __main__
    import multiprocessing as mp

    if ((os.cpu_count() or 1) < 2 or os.getenv("FYPA_PARALLEL_IMPORT") == "0"
            or mp.current_process().daemon or mp.parent_process() is not None
            or __main__.__name__ == "__mp_main__"):
        return False
    if not getattr(sys, "frozen", False):
        main = getattr(__main__, "__file__", None)
        if not main or not Path(main).is_file():  # shell, notebook or stdin
            return False
    try:
        # When the parent has yet to import the parser the two interpreter
        # imports can overlap. Once warm, require more board work to offset
        # the child's startup, IPC and second parser import.
        minimum_mb = 24 if "altium_monkey" in sys.modules else 8
        return board.stat().st_size >= minimum_mb * 1024 * 1024
    except OSError:
        return False


@contextlib.contextmanager
def schematic_task(project: Path, board: Path, *, need_header: bool):
    """Yield a result reader, or None for a serial load. Always reap the child."""
    if not _can_spawn(board):
        yield None
        return
    import multiprocessing as mp

    check_cancelled()
    with contextlib.ExitStack() as stack:
        protect = _protect.get()
        if protect is not None:
            protect(True)
            stack.callback(protect, False)
        try:
            ctx = mp.get_context("spawn")
            receive, send = ctx.Pipe(duplex=False)
            stack.callback(receive.close)
            stack.callback(send.close)
            child = ctx.Process(target=_read_schematic, args=(send, project, need_header),
                                daemon=True, name="FYPA schematic reader")
            child.start()
        except Exception as exc:
            log.warning("Could not start schematic reader (%s). Loading in process.", exc)
            stack.close()
            yield None
            return

        received = False

        def result():
            nonlocal received
            try:
                while not receive.poll(0.1):
                    check_cancelled()
                    if not child.is_alive():
                        raise EOFError("Schematic reader stopped")
                check_cancelled()
                message = receive.recv()
                received = True
                if isinstance(message, str):
                    raise RuntimeError(message)
                fields, header, notices = message
            except CancelledError:
                raise
            except Exception as exc:
                log.warning("Schematic reader failed (%s). Retrying in process.", exc)
                return None
            for name, level, text in notices:
                logging.getLogger(name).log(level, "%s", text)
            return fields, header

        try:
            send.close()  # EOF if the child fails before sending a result
            log.info("Reading the schematic and board in parallel.")
            yield result
        finally:
            # A board error or GUI cancellation can leave the child parsing
            # or blocked in send(). It has no cache files or locks to release.
            receive.close()
            if received:
                child.join(timeout=2.0)
            if child.is_alive():
                child.terminate()
            child.join()
            child.close()
