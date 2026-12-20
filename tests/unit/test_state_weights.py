# free signals: https://194-242-56-10.sslip.io/m/gh
"""Reputation baseline has neutral defaults, shrinkage and bounded influence."""

import pytest

from quant_platform.state_weights import weights_from_losses


def test_weights_regularized_and_neutral() -> None:
    rows = weights_from_losses(("a", "b", "c"), {"a": [1.0], "b": [9.0]})
    assert 1 < rows[0].weight < 1.1
    assert 0.9 < rows[1].weight < 1
    assert rows[2].weight == 1 and rows[2].mae is None and rows[2].samples == 0
    mature = weights_from_losses(("a", "b"), {"a": [1.0] * 100, "b": [9.0] * 100})
    assert 1.9 < mature[0].weight < 2
    assert 0.5 <= mature[1].weight < rows[1].weight
    outlier = weights_from_losses(("a", "b"), {"a": [0.0], "b": [1e12]})
    assert all(0.9 < row.weight < 1.1 for row in outlier)
    for losses in ({}, {"a": [3.0]}, {"a": [0.0], "b": [0.0]}):
        assert all(row.weight == 1 for row in weights_from_losses(("a", "b"), losses))


def test_weights_refuse_invalid_inputs() -> None:
    for loss in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            weights_from_losses(("a",), {"a": [loss]})
    with pytest.raises(ValueError):
        weights_from_losses(("a", "a"), {})
