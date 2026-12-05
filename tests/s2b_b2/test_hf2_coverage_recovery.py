"""Independent controls for bounded fit-bin uncertainty recovery."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills" / "ios-icon-studio" / "scripts"))

import icon_studio.extract as extract_module


def _eotf(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _oetf(value: float) -> float:
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _code(value: float, depth: int, space: str) -> int:
    maximum = (1 << depth) - 1
    encoded = value if space == "encoded" else _oetf(value)
    return min(maximum, max(0, math.floor(encoded * maximum + 0.5)))


def _work(code: int, depth: int, space: str) -> float:
    value = code / ((1 << depth) - 1)
    return value if space == "encoded" else _eotf(value)


def _bin(code: int, depth: int, space: str) -> tuple[float, float]:
    maximum = (1 << depth) - 1
    low, high = max(0, 2 * code - 1), min(2 * maximum, 2 * code + 1)
    if space == "encoded":
        return low / (2 * maximum), high / (2 * maximum)
    return _eotf(low / (2 * maximum)), _eotf(high / (2 * maximum))


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float]:
    size = len(vector)
    rows = [matrix[i][:] + [vector[i]] for i in range(size)]
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(rows[row][column]))
        if abs(rows[pivot][column]) < 1e-12:
            raise ValueError("independent fixture design is rank deficient")
        rows[column], rows[pivot] = rows[pivot], rows[column]
        divisor = rows[column][column]
        rows[column] = [value / divisor for value in rows[column]]
        for row in range(size):
            if row != column:
                factor = rows[row][column]
                rows[row] = [rows[row][index] - factor * rows[column][index] for index in range(size + 1)]
    return [rows[index][size] for index in range(size)]


def _coordinates(one_sided: bool = False) -> list[tuple[int, int, bool]]:
    if one_sided:
        positions = [(x, y, x) for x in (0, 1, 2, 3, 4) for y in (-4, -2, 0, 2, 4)]
    else:
        positions = [(x, y, (x + 4) // 2) for x in (-4, -2, 0, 2, 4) for y in (-4, -2, 0, 2, 4)]
    result = []
    for x, y, ix in positions:
        iy = (y + 4) // 2
        result.append((x, y, (3 * ix + 2 * iy) % 5 == 0))
    return result


def _samples(depth: int, space: str, kind: str, one_sided: bool = False) -> list:
    maximum = (1 << depth) - 1
    base = (0.30, 0.45, 0.60)
    gradient_x, gradient_y = (0.012, -0.010, 0.008), (0.006, 0.009, -0.011)
    result = []
    for dx, dy, holdout in _coordinates(one_sided):
        channels = []
        ix, iy = (dx if one_sided else (dx + 4) // 2), (dy + 4) // 2
        for channel in range(3):
            if kind == "affine-encoded" and space == "encoded":
                code_base = (maximum // 2, maximum // 3, (2 * maximum) // 3)[channel]
                slopes = (((1, 2), (2, -1), (-1, 1)) if depth == 8 else
                          ((257, 173), (131, -211), (-193, 101)))[channel]
                channels.append(code_base + slopes[0] * dx + slopes[1] * dy)
                continue
            value = base[channel]
            if kind != "constant":
                value += gradient_x[channel] * dx + gradient_y[channel] * dy
            if kind == "noisy":
                value += 0.03 if (ix + iy) % 2 == 0 else -0.03
            elif kind == "two-population":
                value += -0.06 if ix < 2 else 0.06
            channels.append(_code(value, depth, space))
        result.append((dx / 8.0, dy / 8.0, tuple(channels), holdout))
    return result


def _independent_fit(samples: list, depth: int, space: str, model: str) -> tuple[list, list, float, tuple, tuple]:
    fit = [sample for sample in samples if not sample[3]]
    dimension = 1 if model == "constant" else 3
    rows = [[1.0] if model == "constant" else [1.0, sample[0], sample[1]] for sample in fit]
    gram = [[sum(row[i] * row[j] for row in rows) for j in range(dimension)] for i in range(dimension)]
    inverse_target = _solve(gram, [1.0] + [0.0] * (dimension - 1))
    weights = [sum(row[i] * inverse_target[i] for i in range(dimension)) for row in rows]
    coefficients, quantization, residual_envelope = [], [], []
    for channel in range(3):
        values = [_work(sample[2][channel], depth, space) for sample in fit]
        rhs = [sum(row[i] * value for row, value in zip(rows, values)) for i in range(dimension)]
        coefficients.append(_solve(gram, rhs))
        quantization.append(sum(abs(weight) * max(_work(sample[2][channel], depth, space) - _bin(sample[2][channel], depth, space)[0],
                                                  _bin(sample[2][channel], depth, space)[1] - _work(sample[2][channel], depth, space))
                                for weight, sample in zip(weights, fit)))
        residual_envelope.append(max(abs(sum(coefficient * item for coefficient, item in zip(
            coefficients[channel], [1.0] if model == "constant" else [1.0, sample[0], sample[1]])) -
            _work(sample[2][channel], depth, space)) for sample in samples))
    return coefficients, weights, sum(abs(weight) for weight in weights), tuple(quantization), tuple(residual_envelope)


class FitBinRecoveryTests(unittest.TestCase):
    def test_fixed_constant_and_affine_controls_have_independent_witnesses(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                constant = _samples(depth, space, "constant")
                affine = _samples(depth, space, "affine-encoded" if space == "encoded" else "affine-linear")
                for model, samples in (("constant", constant), ("affine", affine)):
                    fit = [sample for sample in samples if not sample[3]]
                    coefficients, weights, l1_norm, q_expected, r_expected = _independent_fit(samples, depth, space, model)
                    witness = extract_module._fit_bin_compatible_witness(fit, coefficients, depth, space, model)
                    self.assertEqual(witness["status"], "verified", (depth, space, model, witness))
                    self.assertLessEqual(witness["maximum_interval_violation"], 1e-10)
                    self.assertGreater(max(q_expected), 0.0)
                    self.assertLessEqual(max(r_expected), 0.04)
                    self.assertAlmostEqual(sum(abs(weight) for weight in weights), l1_norm, delta=1e-12)
                    runtime_fit = extract_module._fit_local(samples, 0, 0, 8, depth, space, model,
                                                            10, 1000.0, 0.04)
                    self.assertIsNone(runtime_fit["reason"], (depth, space, model, runtime_fit))
                    self.assertAlmostEqual(runtime_fit["prediction_l1_norm"], l1_norm, delta=1e-12)
                    self.assertLessEqual(max(q_expected[channel] + r_expected[channel] for channel in range(3)), 0.04)
                    self.assertLessEqual(max(runtime_fit["uncertainty"]), 0.04)
                    for channel in range(3):
                        for sample in fit:
                            row = [1.0] if model == "constant" else [1.0, sample[0], sample[1]]
                            prediction = sum(witness["coefficients"][channel][i] * row[i] for i in range(len(row)))
                            low, high = _bin(sample[2][channel], depth, space)
                            self.assertLessEqual(low - 1e-10, prediction)
                            self.assertGreaterEqual(high + 1e-10, prediction)
                    if model == "constant":
                        self.assertLess(max(r_expected), 1e-12)

    def test_noisy_and_two_population_controls_do_not_claim_fit_bin_compatibility(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                for kind in ("noisy", "two-population"):
                    samples = _samples(depth, space, kind)
                    fit = [sample for sample in samples if not sample[3]]
                    coefficients, _, _, _, _ = _independent_fit(samples, depth, space, "affine")
                    witness = extract_module._fit_bin_compatible_witness(fit, coefficients, depth, space, "affine")
                    self.assertNotEqual(witness["status"], "verified", (depth, space, kind, witness))
                    result = extract_module._fit_local(samples, 0, 0, 8, depth, space, "affine", 10, 1000.0, 0.04)
                    self.assertIn(result["reason"], {"uncertainty-exceeded", "holdout-residual"},
                                  (depth, space, kind, result.get("reason")))
                    self.assertNotEqual(result.get("fit_bin_witness", {}).get("status"), "verified")

    def test_fit_witness_budget_exhaustion_preserves_conservative_result(self):
        samples = _samples(8, "encoded", "noisy")
        fit = [sample for sample in samples if not sample[3]]
        coefficients, _, _, _, _ = _independent_fit(samples, 8, "encoded", "affine")
        budget = [0, 0]
        witness = extract_module._fit_bin_compatible_witness(fit, coefficients, 8, "encoded", "affine", budget)
        self.assertEqual(witness["status"], "work-budget")
        self.assertEqual(budget[1], 0)
        with self.assertRaises(extract_module.StudioError) as deadline_error:
            extract_module._fit_bin_compatible_witness(fit, coefficients, 8, "encoded", "affine", deadline=-1.0)
        self.assertEqual(deadline_error.exception.code, "limit-exceeded")

    def test_one_sided_support_increases_influence_norm_and_quantization(self):
        for depth in (8, 16):
            centered = _samples(depth, "encoded", "affine-encoded")
            one_sided = _samples(depth, "encoded", "affine-encoded", one_sided=True)
            _, _, centered_l1, centered_q, _ = _independent_fit(centered, depth, "encoded", "affine")
            _, _, one_sided_l1, one_sided_q, _ = _independent_fit(one_sided, depth, "encoded", "affine")
            self.assertGreater(one_sided_l1, centered_l1)
            self.assertGreater(max(one_sided_q), max(centered_q))

    def test_rank_deficient_and_nearly_collinear_affine_support_still_abstains(self):
        for y_values in ((0.0,) * 8, tuple(((index % 3) - 1) * 1e-6 for index in range(8))):
            samples = []
            for index, y_value in enumerate(y_values):
                code = 30000 + index * 17
                samples.append((index / 16.0, y_value, (code, code + 1, code + 2), index % 5 == 0))
            result = extract_module._fit_local(samples, 0, 0, 8, 16, "encoded", "affine", 6, 1000.0, 0.04)
            self.assertEqual(result["reason"], "ill-conditioned")
            self.assertNotEqual(result.get("fit_bin_witness", {}).get("status"), "verified")

    def test_affine_constant_fallback_preserves_each_attempt_in_the_budget_ledger(self):
        samples = _samples(8, "encoded", "affine-encoded")
        failed_affine = {"reason": "ill-conditioned"}
        accepted_constant = {"predictions": (0.3, 0.4, 0.5), "uncertainty": (0.01, 0.01, 0.01), "reason": None}
        parameters = {"radius": 8, "model": "affine", "minimum_samples": 10,
                      "condition_limit": 1000.0, "maximum_holdout_error": 0.04, "fallback": "constant"}
        with mock.patch.object(extract_module, "_local_samples", side_effect=(samples, samples)), \
                mock.patch.object(extract_module, "_fit_local",
                                  side_effect=(failed_affine, failed_affine, accepted_constant, accepted_constant)):
            result = extract_module._local_models({}, bytearray(), 1, 1, 0, 0, 8, "encoded", "fixture",
                                                  parameters, {})
        self.assertTrue(result["fallback_used"])
        self.assertEqual([(attempt["label"], attempt["model"]) for attempt in result["fit_attempts"]],
                         [("foreground", "affine"), ("background", "affine"),
                          ("foreground", "constant"), ("background", "constant")])


if __name__ == "__main__":
    unittest.main()
