"""The layer prefix can only be reused for the same immutable outlines."""
from dataclasses import replace
import weakref

import pytest
import shapely

from pdnsolver import solver as S
from tests.test_mesh_assembly_cache import _strip_problem


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(S, "_layer_prefix", None)


def test_prefix_is_independent_of_connection_and_grouping_mutations(monkeypatch):
    prob = _strip_problem(1.)
    h = S._mesh_assembly_fingerprint(prob, None)
    layer = prob.layers[0]
    saved = S._layer_prefix
    assert saved is not None
    original = shapely.to_wkb

    def check(geom, *a, **kw):
        assert geom is not layer.shape
        return original(geom, *a, **kw)

    monkeypatch.setattr(shapely, "to_wkb", check)
    assert S._mesh_assembly_fingerprint(prob, None) == h
    n = prob.networks[0]
    prior = n.connections[0]
    n.connections[0] = replace(prior, point=shapely.Point(.1, .3))
    assert S._mesh_assembly_fingerprint(prob, None) != h
    n.connections[0] = prior
    assert S._mesh_assembly_fingerprint(prob, None) == h
    assert S._layer_prefix is saved


@pytest.mark.parametrize("edit", ["shape", "grid", "config", "conductance", "mode", "order"])
def test_prefix_invalidations(edit):
    prob = _strip_problem(1.)
    src = prob.layers[0]
    layers = [src, replace(src, shape=shapely.box(2., 3., 4., 5.))]
    config, mode = ("mesh", .3), False
    before = S._mesh_layer_prefix(layers, config, mode).digest()
    if edit == "shape":
        layers[0] = replace(src, shape=shapely.box(0., 0., 2., 2.))
    elif edit == "grid":
        layers[0] = replace(src, shape=shapely.set_precision(src.shape, .125))
    elif edit == "config":
        config = ("mesh", .6)
    elif edit == "conductance":
        layers[0] = replace(src, conductance=src.conductance * .9)
    elif edit == "mode":
        mode = True
    elif edit == "order":
        layers.reverse()
    changed = S._mesh_layer_prefix(layers, config, mode).digest()
    # The prefix covers topology. Assembly keys also compare sheet values.
    assert (changed == before) == (edit == "conductance")
    S._layer_prefix = None
    assert S._mesh_layer_prefix(layers, config, mode).digest() == changed


def test_prefix_releases_shapes_and_rejects_equal_but_reloaded_objects():
    first = _strip_problem(1.)
    ref = weakref.ref(first.layers[0].shape)
    digest = S._mesh_assembly_fingerprint(first, None)
    saved = S._layer_prefix
    del first
    assert ref() is None
    assert S._mesh_assembly_fingerprint(_strip_problem(1.), None) == digest
    assert S._layer_prefix is not saved


def test_explicit_clear_discards_prefix():
    S._mesh_assembly_fingerprint(_strip_problem(1.), None)
    assert S._layer_prefix is not None
    S.free_mesh_assembly_cache()
    assert S._layer_prefix is None
