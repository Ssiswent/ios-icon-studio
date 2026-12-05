"""Bounded, conditional matte projection and layer extraction."""

from __future__ import annotations

import hashlib
import itertools
import math
import os
import time
from array import array
from fractions import Fraction
from pathlib import Path

from .layer_ops import (
    MAX_AGGREGATE_INPUT_BYTES,
    MAX_CANVAS,
    MAX_OPERATION_SECONDS,
    MAX_PIXELS,
    MAX_PUBLISHED_BYTES,
    MAX_RETAINED_METADATA_BYTES,
    _checked_png,
    _json_bytes,
    _object_map,
    _png,
    _publish,
    _sample,
    _validate_space,
)
from .safeio import MAX_INPUT_BYTES, StudioError, checked_path, read_bounded, sha256_bytes


SPEC_SCHEMA = "ios-icon-studio-layer-extraction-spec-1.0"
REPORT_SCHEMA = "ios-icon-studio-layer-extraction-report-1.0"
MAX_UNKNOWN_PIXELS = 1_048_576
MAX_LOCAL_WORK = 50_000_000
MAX_WORKING_BYTES = 512 * 1024 * 1024
MAX_SPEC_BYTES = 2 * 1024 * 1024
MAX_REPORT_BYTES = 8 * 1024 * 1024
PROVENANCE = {"unknown": 0, "inferred": 85, "derived": 170, "measured": 255}
REASONS = {
    "none": 0,
    "outside-scope": 1,
    "unidentifiable": 2,
    "model-residual": 3,
    "uncertainty-exceeded": 4,
    "insufficient-support": 5,
    "ill-conditioned": 6,
    "holdout-residual": 7,
    "gamut-violation": 8,
    "underdetermined": 9,
}
_COLOR_METADATA = {b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"cICP"}


def _fail(code: str, message: str, details: dict | None = None) -> None:
    raise StudioError(code, message, details)


def _keys(value: object, required: set[str], label: str, code: str = "invalid-extraction-spec") -> dict:
    if not isinstance(value, dict) or set(value) != required:
        _fail(code, f"{label} must contain exactly: {', '.join(sorted(required))}")
    return value


def _integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        _fail("invalid-extraction-spec", f"{label} must be an integer from {minimum} through {maximum}")
    return value


def _number(value: object, label: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
        _fail("invalid-extraction-spec", f"{label} must be a finite number from {minimum} through {maximum}")
    return float(value)


def _check_time(deadline: float) -> None:
    if time.monotonic() > deadline:
        _fail("limit-exceeded", "S2-B2 extraction exceeded its cooperative 180-second deadline")


def _srgb_decode(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _srgb_encode(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _half_up(value: Fraction | float) -> int:
    if isinstance(value, Fraction):
        if value < 0:
            return -_half_up(-value)
        return (2 * value.numerator + value.denominator) // (2 * value.denominator)
    return math.floor(value + 0.5)


def _code(value: Fraction | float, depth: int) -> int:
    maximum = (1 << depth) - 1
    return min(maximum, max(0, _half_up(value * maximum)))


def _sample_value(samples: bytes, index: int, channels: int, depth: int) -> tuple[int, ...]:
    bps = depth // 8
    offset = index * channels * bps
    if depth == 8:
        return tuple(samples[offset:offset + channels])
    return tuple((samples[offset + 2 * i] << 8) | samples[offset + 2 * i + 1] for i in range(channels))


def _sample_work(code: int, depth: int, space: str) -> Fraction | float:
    maximum = (1 << depth) - 1
    if space == "encoded":
        return Fraction(code, maximum)
    return _srgb_decode(code / maximum)


def _sample_bin(code: int, depth: int, space: str) -> tuple[Fraction, Fraction] | tuple[float, float]:
    maximum = (1 << depth) - 1
    low_code, high_code = max(0, 2 * code - 1), min(2 * maximum, 2 * code + 1)
    if space == "encoded":
        return Fraction(low_code, 2 * maximum), Fraction(high_code, 2 * maximum)
    return _srgb_decode(low_code / (2 * maximum)), _srgb_decode(high_code / (2 * maximum))


def _floor_code(value: Fraction | float, depth: int) -> int:
    maximum = (1 << depth) - 1
    scaled = value * maximum
    if isinstance(scaled, Fraction):
        return max(0, scaled.numerator // scaled.denominator)
    return max(0, math.floor((scaled - 1e-12)))


def _ceil_code(value: Fraction | float, depth: int) -> int:
    maximum = (1 << depth) - 1
    scaled = value * maximum
    if isinstance(scaled, Fraction):
        return min(maximum, -((-scaled.numerator) // scaled.denominator))
    return min(maximum, math.ceil(scaled + 1e-12))


def _output_rgb_code(value: Fraction | float, depth: int, space: str) -> int:
    if space == "linear-srgb":
        return _code(_srgb_encode(float(value)), depth)
    return _code(value, depth)


def _known_interval(composite: tuple[int, int, int], foreground: tuple[int, int, int],
                    background: tuple[int, int, int], depth: int, space: str) -> tuple[Fraction | float, Fraction | float] | str:
    lower: Fraction | float = Fraction(0, 1) if space == "encoded" else 0.0
    upper: Fraction | float = Fraction(1, 1) if space == "encoded" else 1.0
    informative = False
    inconsistent_equal = False
    for c_code, f_code, b_code in zip(composite, foreground, background):
        c_low, c_high = _sample_bin(c_code, depth, space)
        f_value, b_value = _sample_work(f_code, depth, space), _sample_work(b_code, depth, space)
        difference = f_value - b_value
        if difference == 0:
            if c_high < b_value or c_low > b_value:
                inconsistent_equal = True
            continue
        informative = True
        first, second = (c_low - b_value) / difference, (c_high - b_value) / difference
        channel_low, channel_high = min(first, second), max(first, second)
        lower, upper = max(lower, channel_low), min(upper, channel_high)
        if lower > upper:
            return "model-residual"
    if inconsistent_equal:
        return "model-residual"
    if not informative:
        return "unidentifiable"
    return lower, upper


def _projection_estimate(composite: tuple[int, int, int], foreground: tuple[int, int, int],
                         background: tuple[int, int, int], depth: int, space: str) -> Fraction | float | None:
    numerator: Fraction | float = Fraction(0, 1) if space == "encoded" else 0.0
    denominator: Fraction | float = Fraction(0, 1) if space == "encoded" else 0.0
    for c_code, f_code, b_code in zip(composite, foreground, background):
        c_value = _sample_work(c_code, depth, space)
        f_value, b_value = _sample_work(f_code, depth, space), _sample_work(b_code, depth, space)
        difference = f_value - b_value
        numerator += difference * (c_value - b_value)
        denominator += difference * difference
    if denominator == 0:
        return None
    return min(1, max(0, numerator / denominator))


def _local_alpha_interval(composite: tuple[int, int, int], foreground: tuple[float, ...],
                          background: tuple[float, ...], foreground_error: tuple[float, ...],
                          background_error: tuple[float, ...], depth: int, space: str) -> tuple[float, float] | str:
    intersection_low, intersection_high = 0.0, 1.0
    informative = False
    allowance = 1e-12

    def constrain_at_most(base: float, slope: float, limit: float) -> bool:
        nonlocal intersection_low, intersection_high
        limit += allowance
        if abs(slope) <= allowance:
            return base <= limit
        bound = (limit - base) / slope
        if slope > 0:
            intersection_high = min(intersection_high, bound)
        else:
            intersection_low = max(intersection_low, bound)
        return intersection_low <= intersection_high + allowance

    def constrain_at_least(base: float, slope: float, limit: float) -> bool:
        nonlocal intersection_low, intersection_high
        limit -= allowance
        if abs(slope) <= allowance:
            return base >= limit
        bound = (limit - base) / slope
        if slope > 0:
            intersection_low = max(intersection_low, bound)
        else:
            intersection_high = min(intersection_high, bound)
        return intersection_low <= intersection_high + allowance

    for channel, c_code in enumerate(composite):
        c_low, c_high = _sample_bin(c_code, depth, space)
        c_low, c_high = float(c_low), float(c_high)
        f_low = max(0.0, foreground[channel] - foreground_error[channel])
        f_high = min(1.0, foreground[channel] + foreground_error[channel])
        b_low = max(0.0, background[channel] - background_error[channel])
        b_high = min(1.0, background[channel] + background_error[channel])
        prior_low, prior_high = intersection_low, intersection_high
        if not constrain_at_most(b_low, f_low - b_low, c_high):
            return "model-residual"
        if not constrain_at_least(b_high, f_high - b_high, c_low):
            return "model-residual"
        if intersection_low > intersection_high + allowance:
            return "model-residual"
        if intersection_low > prior_low + allowance or intersection_high < prior_high - allowance:
            informative = True
    if not informative:
        return "unidentifiable"
    return max(0.0, intersection_low), min(1.0, intersection_high)


def _solve3(matrix: list[list[float]], vector: list[float]) -> tuple[list[float], float] | None:
    augmented = [row[:] + [1.0 if i == j else 0.0 for j in range(3)] + [value]
                 for i, (row, value) in enumerate(zip(matrix, vector))]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(augmented[row][column]))
        magnitude = abs(augmented[pivot][column])
        if magnitude < 1e-12:
            return None
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        augmented[column] = [value / divisor for value in augmented[column]]
        for row in range(3):
            if row != column:
                factor = augmented[row][column]
                augmented[row] = [augmented[row][index] - factor * augmented[column][index] for index in range(7)]
    solution = [augmented[index][6] for index in range(3)]
    inverse = [row[3:6] for row in augmented]
    norm = max(sum(abs(value) for value in row) for row in matrix)
    inverse_norm = max(sum(abs(value) for value in row) for row in inverse)
    return solution, norm * inverse_norm


def _fit_bin_compatible_witness(fit: list[tuple[float, float, tuple[int, int, int], bool]],
                                initial: list[list[float]], depth: int, space: str, model: str,
                                work_budget: list[int] | None = None, deadline: float | None = None) -> dict:
    dimension = 1 if model == "constant" else 3
    rows = [[1.0] if model == "constant" else [1.0, item[0], item[1]] for item in fit]
    norm_squares = [sum(value * value for value in row) for row in rows]
    solutions = []
    final_violations = []
    work_units = 0

    def spend() -> bool:
        nonlocal work_units
        if deadline is not None and work_units % 1024 == 0:
            _check_time(deadline)
        if work_budget is not None:
            if work_budget[0] <= 0:
                return False
            work_budget[0] -= 1
            work_budget[1] += 1
        work_units += 1
        return True

    def max_violation(coefficients: list[float], bounds: list[tuple[float, float]]) -> float | None:
        violation = 0.0
        for row, (lower, upper) in zip(rows, bounds):
            if not spend():
                return None
            predicted = sum(row[index] * coefficients[index] for index in range(dimension))
            violation = max(violation, lower - predicted, predicted - upper, 0.0)
        return violation

    for channel in range(3):
        bounds = [(float(_sample_bin(item[2][channel], depth, space)[0]),
                   float(_sample_bin(item[2][channel], depth, space)[1])) for item in fit]
        coefficients = list(initial[channel][:dimension])
        corrections = [[0.0] * dimension for _ in fit]
        violation = max_violation(coefficients, bounds)
        if violation is None:
            return {"status": "work-budget", "work_units": work_units}
        if violation > 1e-10:
            verified = False
            for _ in range(256):
                for index, (row, (lower, upper)) in enumerate(zip(rows, bounds)):
                    if not spend():
                        return {"status": "work-budget", "work_units": work_units}
                    shifted = [coefficients[i] + corrections[index][i] for i in range(dimension)]
                    predicted = sum(row[i] * shifted[i] for i in range(dimension))
                    boundary = lower if predicted < lower else upper if predicted > upper else None
                    if boundary is None:
                        projected = shifted
                    else:
                        scale = (boundary - predicted) / norm_squares[index]
                        projected = [shifted[i] + scale * row[i] for i in range(dimension)]
                    corrections[index] = [shifted[i] - projected[i] for i in range(dimension)]
                    coefficients = projected
                violation = max_violation(coefficients, bounds)
                if violation is None:
                    return {"status": "work-budget", "work_units": work_units}
                if violation <= 1e-10:
                    verified = True
                    break
            if not verified:
                return {"status": "not-verified-within-sweep-limit", "work_units": work_units,
                        "maximum_interval_violation": violation}
        solutions.append(coefficients + [0.0] * (3 - dimension))
        final_violations.append(violation)
    return {"status": "verified", "coefficients": tuple(tuple(channel) for channel in solutions),
            "work_units": work_units, "maximum_interval_violation": max(final_violations, default=0.0)}


def _fit_local(samples: list[tuple[float, float, tuple[int, int, int], bool]], center_x: int, center_y: int,
               radius: int, depth: int, space: str, model: str, minimum_samples: int,
               condition_limit: float, maximum_holdout_error: float,
               witness_work_budget: list[int] | None = None, deadline: float | None = None) -> dict:
    if len(samples) < minimum_samples:
        return {"reason": "insufficient-support", "sample_count": len(samples)}
    fit = [item for item in samples if not item[3]]
    holdout = [item for item in samples if item[3]]
    if len(fit) < (3 if model == "constant" else 4) or not holdout:
        return {"reason": "insufficient-support", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout)}
    coordinates = [(1.0, item[0], item[1]) for item in fit]
    if model == "constant":
        coefficients = [[sum(_float_work(item[2][channel], depth, space) for item in fit) / len(fit), 0.0, 0.0]
                        for channel in range(3)]
        condition = 1.0
        prediction_leverage = 1.0 / len(fit)
        prediction_weights = [1.0 / len(fit)] * len(fit)
        parameter_count = 1
    else:
        normal = [[sum(row[i] * row[j] for row in coordinates) for j in range(3)] for i in range(3)]
        coefficients = []
        condition = 0.0
        for channel in range(3):
            values = [_float_work(item[2][channel], depth, space) for item in fit]
            rhs = [sum(row[i] * value for row, value in zip(coordinates, values)) for i in range(3)]
            solved = _solve3(normal, rhs)
            if solved is None:
                return {"reason": "ill-conditioned", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout)}
            coef, pivot_condition = solved
            coefficients.append(coef)
            condition = max(condition, pivot_condition)
        if condition > condition_limit:
            return {"reason": "ill-conditioned", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout), "condition_estimate": condition}
        leverage_solution = _solve3(normal, [1.0, 0.0, 0.0])
        if leverage_solution is None:
            return {"reason": "ill-conditioned", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout), "condition_estimate": condition}
        prediction_leverage = max(0.0, leverage_solution[0][0])
        prediction_weights = [sum(row[index] * leverage_solution[0][index] for index in range(3))
                              for row in coordinates]
        parameter_count = 3
    prediction_l1_norm = sum(abs(weight) for weight in prediction_weights)
    residuals = [[], [], []]
    for x, y, observed, _ in holdout:
        for channel in range(3):
            predicted = coefficients[channel][0] + coefficients[channel][1] * x + coefficients[channel][2] * y
            residuals[channel].append(abs(predicted - _float_work(observed[channel], depth, space)))
    maximum_residual = max(max(values) for values in residuals)
    if maximum_residual > maximum_holdout_error:
        return {"reason": "holdout-residual", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout),
                "holdout_maximum_residual": maximum_residual, "condition_estimate": condition,
                "prediction_leverage": prediction_leverage, "prediction_l1_norm": prediction_l1_norm}
    predictions = tuple(coefficients[channel][0] for channel in range(3))
    fit_distances = [(math.hypot(x * radius, y * radius), x, y, observed) for x, y, observed, _ in fit]
    nearest_fit_distance = min(item[0] for item in fit_distances)
    local_fit_samples = [item for item in fit_distances if item[0] <= nearest_fit_distance + 1.0]
    local_fit_residuals = [0.0, 0.0, 0.0]
    local_fit_residual_minima = [math.inf, math.inf, math.inf]
    local_fit_residual_maxima = [-math.inf, -math.inf, -math.inf]
    for _, x, y, observed in local_fit_samples:
        for channel in range(3):
            predicted = coefficients[channel][0] + coefficients[channel][1] * x + coefficients[channel][2] * y
            local_residual = predicted - _float_work(observed[channel], depth, space)
            local_fit_residuals[channel] = max(local_fit_residuals[channel], abs(local_residual))
            local_fit_residual_minima[channel] = min(local_fit_residual_minima[channel], local_residual)
            local_fit_residual_maxima[channel] = max(local_fit_residual_maxima[channel], local_residual)
    local_fit_residual_ranges = tuple(local_fit_residual_maxima[channel] - local_fit_residual_minima[channel]
                                      for channel in range(3))
    degrees_of_freedom = max(1, len(fit) - parameter_count)
    fit_residual_energy = [0.0, 0.0, 0.0]
    fit_residual_maxima = [0.0, 0.0, 0.0]
    fit_residual_minima = [math.inf, math.inf, math.inf]
    fit_residual_upper = [-math.inf, -math.inf, -math.inf]
    fit_sample_bins = [0.0, 0.0, 0.0]
    for x, y, observed, _ in fit:
        for channel in range(3):
            predicted = coefficients[channel][0] + coefficients[channel][1] * x + coefficients[channel][2] * y
            residual = predicted - _float_work(observed[channel], depth, space)
            fit_residual_energy[channel] += residual * residual
            fit_residual_maxima[channel] = max(fit_residual_maxima[channel], abs(residual))
            fit_residual_minima[channel] = min(fit_residual_minima[channel], residual)
            fit_residual_upper[channel] = max(fit_residual_upper[channel], residual)
            fit_sample_bins[channel] = max(fit_sample_bins[channel], _half_sample_bin(observed[channel], depth, space))
    fit_residual_ranges = tuple(fit_residual_upper[channel] - fit_residual_minima[channel] for channel in range(3))
    prediction_uncertainty = tuple(math.sqrt(20.0) * math.sqrt(energy / degrees_of_freedom) *
                                   math.sqrt(prediction_leverage) for energy in fit_residual_energy)
    holdout_residual_maxima = tuple(max(values) for values in residuals)
    quantization_uncertainty = tuple(max(max(_half_sample_bin(item[2][channel], depth, space) for item in holdout),
                                         fit_sample_bins[channel]) for channel in range(3))
    # The fit uses the complete declared support, so its observed residual envelope also spans that support.
    uncertainty = tuple(holdout_residual_maxima[channel] + fit_residual_maxima[channel] +
                        fit_residual_ranges[channel] + quantization_uncertainty[channel] + prediction_uncertainty[channel]
                        for channel in range(3))
    v2_uncertainty = uncertainty
    uncertainty_model = "v2-empirical"
    witness = {"status": "not-attempted", "work_units": 0}
    fit_bin_quantization = None
    fit_bin_residual_envelope = None
    fit_bin_candidate_uncertainty = None
    if any(error > maximum_holdout_error for error in v2_uncertainty):
        witness = _fit_bin_compatible_witness(fit, coefficients, depth, space, model,
                                              witness_work_budget, deadline)
        if witness["status"] == "verified":
            fit_bin_quantization = tuple(sum(abs(weight) * _half_sample_bin(item[2][channel], depth, space)
                                             for weight, item in zip(prediction_weights, fit))
                                         for channel in range(3))
            fit_bin_residual_envelope = tuple(max(holdout_residual_maxima[channel], fit_residual_maxima[channel])
                                              for channel in range(3))
            fit_bin_candidate_uncertainty = tuple(fit_bin_quantization[channel] + fit_bin_residual_envelope[channel]
                                                 for channel in range(3))
            if all(error <= maximum_holdout_error for error in fit_bin_candidate_uncertainty):
                uncertainty = fit_bin_candidate_uncertainty
                uncertainty_model = "fit-bin-compatible-conditional"
    if any(error > maximum_holdout_error for error in uncertainty):
        return {"reason": "uncertainty-exceeded", "sample_count": len(samples), "fit_count": len(fit), "holdout_count": len(holdout),
                "holdout_maximum_residual": maximum_residual, "condition_estimate": condition,
                "prediction_leverage": prediction_leverage, "prediction_l1_norm": prediction_l1_norm,
                "prediction_uncertainty": prediction_uncertainty,
                "nearest_fit_distance": nearest_fit_distance,
                "local_fit_residual_maximum": max(local_fit_residuals),
                "local_fit_residual_range_maximum": max(local_fit_residual_ranges),
                "local_fit_residual_by_channel": tuple(local_fit_residuals),
                "local_fit_residual_range_by_channel": local_fit_residual_ranges,
                "holdout_residual_maximum_by_channel": holdout_residual_maxima,
                "fit_residual_maximum_by_channel": tuple(fit_residual_maxima),
                "fit_residual_range_by_channel": fit_residual_ranges,
                "quantization_uncertainty": quantization_uncertainty,
                "uncertainty": uncertainty, "empirical_v2_uncertainty": v2_uncertainty,
                "uncertainty_model": uncertainty_model,
                "fit_bin_witness": witness,
                "fit_bin_quantization_influence": fit_bin_quantization,
                "fit_bin_residual_envelope": fit_bin_residual_envelope,
                "fit_bin_candidate_uncertainty": fit_bin_candidate_uncertainty,
                "fit_residual_maximum": max(fit_residual_maxima)}
    return {"predictions": predictions, "uncertainty": uncertainty, "sample_count": len(samples),
            "fit_count": len(fit), "holdout_count": len(holdout), "holdout_maximum_residual": maximum_residual,
            "condition_estimate": condition, "prediction_leverage": prediction_leverage,
            "prediction_l1_norm": prediction_l1_norm,
            "prediction_uncertainty": prediction_uncertainty, "nearest_fit_distance": nearest_fit_distance,
            "local_fit_residual_maximum": max(local_fit_residuals),
            "local_fit_residual_range_maximum": max(local_fit_residual_ranges),
            "local_fit_residual_by_channel": tuple(local_fit_residuals),
            "local_fit_residual_range_by_channel": local_fit_residual_ranges,
            "holdout_residual_maximum_by_channel": holdout_residual_maxima,
            "fit_residual_maximum_by_channel": tuple(fit_residual_maxima),
            "fit_residual_range_by_channel": fit_residual_ranges,
            "quantization_uncertainty": quantization_uncertainty,
            "fit_residual_maximum": max(fit_residual_maxima),
            "empirical_v2_uncertainty": v2_uncertainty,
            "uncertainty_model": uncertainty_model,
            "fit_bin_witness": witness,
            "fit_bin_quantization_influence": fit_bin_quantization,
            "fit_bin_residual_envelope": fit_bin_residual_envelope,
            "fit_bin_candidate_uncertainty": fit_bin_candidate_uncertainty,
            "model": model, "reason": None}


def _float_work(code: int, depth: int, space: str) -> float:
    return float(_sample_work(code, depth, space))


def _half_sample_bin(code: int, depth: int, space: str) -> float:
    center = _float_work(code, depth, space)
    low, high = _sample_bin(code, depth, space)
    return max(center - float(low), float(high) - center)


def _model_pixel(model: dict, index: int) -> tuple[int, int, int]:
    if model["kind"] == "solid":
        return model["samples"]
    return _sample(model["record"], index % model["width"], index // model["width"])[0:3]


def _validate_declared_endpoint(source: dict, trimap: bytearray, model: dict | None, endpoint: int, label: str,
                                deadline: float) -> None:
    if model is None:
        return
    width = source["facts"]["width"]
    for index, value in enumerate(trimap):
        if index % max(1, width * 4) == 0:
            _check_time(deadline)
        if value == endpoint and _sample(source, index % width, index // width)[0:3] != _model_pixel(model, index):
            _fail("declaration-conflict", f"Declared {label} does not match the registered source at its trusted {label} endpoint",
                  {"pixel_index": index})


def _validate_supplied_alpha_constraints(source: dict, trimap: bytearray, alpha_values, background: dict,
                                         alpha_uncertainty_radius: float, depth: int, space: str,
                                         deadline: float) -> None:
    width = source["facts"]["width"]
    for index, tri in enumerate(trimap):
        if index % 65536 == 0:
            _check_time(deadline)
        if tri == 64:
            continue
        alpha_value = alpha_values[index]
        if tri == 0 and alpha_value != 0 or tri == 255 and alpha_value != (1 << depth) - 1:
            _fail("alpha-trimap-conflict", "Supplied alpha must agree with known background and trusted opaque foreground endpoints")
        if alpha_value == 0 and alpha_uncertainty_radius == 0:
            x, y = index % width, index // width
            composite = _sample(source, x, y)[0:3]
            background_pixel = _model_pixel(background, index)
            for c_code, b_code in zip(composite, background_pixel):
                c_low, c_high = _sample_bin(c_code, depth, space)
                b_value = _sample_work(b_code, depth, space)
                if b_value < c_low or b_value > c_high:
                    _fail("declaration-conflict", "Exact zero supplied alpha conflicts with the declared background and source composite",
                          {"pixel_index": index})


def _supplied_alpha_composite_feasible(composite: tuple[int, int, int], background: tuple[int, int, int],
                                       alpha_low: float, alpha_high: float, depth: int, space: str) -> bool:
    for c_code, b_code in zip(composite, background):
        c_low, c_high = _sample_bin(c_code, depth, space)
        b_value = float(_sample_work(b_code, depth, space))
        possible = [b_value + alpha * (foreground - b_value)
                    for alpha, foreground in itertools.product((alpha_low, alpha_high), (0.0, 1.0))]
        if float(c_high) < min(possible) - 1e-12 or float(c_low) > max(possible) + 1e-12:
            return False
    return True


def _parse_color(root: Path, value: object, label: str, width: int, height: int, depth: int,
                 space: str, deadline: float, allow_missing: bool = False) -> dict | None:
    if value is None and allow_missing:
        return None
    if not isinstance(value, dict) or value.get("kind") not in {"solid", "aligned-image"}:
        _fail("invalid-extraction-spec", f"{label} must be a solid sample triplet or aligned-image reference")
    if value["kind"] == "solid":
        _keys(value, {"kind", "samples"}, label)
        samples = value["samples"]
        if not isinstance(samples, list) or len(samples) != 3:
            _fail("invalid-extraction-spec", f"{label}.samples must contain three native sRGB sample codes")
        maximum = (1 << depth) - 1
        return {"kind": "solid", "samples": tuple(_integer(item, f"{label}.samples", 0, maximum) for item in samples)}
    _keys(value, {"kind", "source"}, label)
    record = _png(root, value["source"], label, "invalid-extraction-input", expected_depth=depth,
                  expected_dimensions=(width, height), deadline=deadline, max_sample_bytes=MAX_WORKING_BYTES,
                  max_metadata_bytes=MAX_RETAINED_METADATA_BYTES)
    facts = record["facts"]
    if facts["color_type"] not in {2, 6} or facts["trns_chunk"] or facts["fully_opaque"] is not True:
        _fail("invalid-extraction-input", f"{label} aligned image must be opaque RGB/RGBA without tRNS")
    _validate_srgb_record(record, label)
    return {"kind": "aligned-image", "record": record, "width": width, "height": height}


def _validate_srgb_record(record: dict, label: str) -> None:
    facts = record["facts"]
    if facts["orientation"] not in {None, 1}:
        _fail("unsupported-orientation", f"{label} must use canonical PNG orientation")
    if facts["icc"] is not None or facts["color_profile"] != "sRGB-chunk" or facts["srgb_metadata_consistent"] is not True:
        _fail("profile-unknown", f"{label} requires a consistent explicit sRGB declaration; arbitrary ICC conversion is unsupported")


def _parse_trimap(root: Path, ref: object, width: int, height: int, deadline: float) -> dict:
    record = _png(root, ref, "trimap", "invalid-trimap", expected_depth=8, expected_color_type=2,
                  expected_dimensions=(width, height), deadline=deadline, max_sample_bytes=MAX_WORKING_BYTES,
                  max_metadata_bytes=MAX_RETAINED_METADATA_BYTES)
    if record["facts"]["trns_chunk"]:
        _fail("invalid-trimap", "Trimap must be opaque 8-bit RGB data without tRNS")
    values = bytearray(width * height)
    samples = record["samples"]
    for index in range(width * height):
        if index % 65536 == 0:
            _check_time(deadline)
        r, g, b = samples[index * 3:index * 3 + 3]
        if r != g or g != b or r not in {0, 64, 128, 255}:
            _fail("invalid-trimap", "Trimap uses equal RGB data codes only: 0, 64, 128, or 255")
        values[index] = r
    record["values"] = values
    return record


def _parse_alpha(root: Path, ref: object, width: int, height: int, depth: int, deadline: float) -> dict:
    record = _png(root, ref, "supplied alpha", "invalid-alpha-data", expected_depth=depth, expected_color_type=2,
                  expected_dimensions=(width, height), deadline=deadline, max_sample_bytes=MAX_WORKING_BYTES,
                  max_metadata_bytes=MAX_RETAINED_METADATA_BYTES)
    if record["facts"]["trns_chunk"]:
        _fail("invalid-alpha-data", "Supplied alpha data must be RGB without tRNS")
    values = bytearray() if depth == 8 else array("H")
    if depth == 16 and values.itemsize != 2:
        _fail("unsupported-runtime", "This Python runtime does not provide a 16-bit unsigned short array")
    for index in range(width * height):
        if index % 65536 == 0:
            _check_time(deadline)
        pixel = _sample_value(record["samples"], index, 3, depth)
        if not pixel[0] == pixel[1] == pixel[2]:
            _fail("invalid-alpha-data", "Supplied alpha data must have equal RGB channels")
        values.append(pixel[0])
    record["values"] = values
    return record


def _store_samples(samples: bytearray, index: int, values: tuple[int, ...], depth: int) -> None:
    bps = depth // 8
    offset = index * len(values) * bps
    if depth == 8:
        samples[offset:offset + len(values)] = bytes(values)
    else:
        for channel, value in enumerate(values):
            samples[offset + channel * 2:offset + channel * 2 + 2] = value.to_bytes(2, "big")


def _set_map(samples: bytearray, index: int, value: int) -> None:
    samples[index * 3:index * 3 + 3] = bytes((value, value, value))


def _uncertainty_code(value: float | None) -> int:
    if value is None or not math.isfinite(value):
        return 254
    code = max(0, math.ceil(max(0.0, value) * 1000))
    return min(253, code) if code <= 253 else 255


def _serialized_alpha_radius(center_code: int, low_code: int, high_code: int, depth: int) -> float:
    maximum_code = (1 << depth) - 1
    return max(center_code - low_code, high_code - center_code) / maximum_code


def _serialized_alpha_within_limit(center_code: int, low_code: int, high_code: int, depth: int,
                                   radius_limit: float) -> bool:
    return _serialized_alpha_radius(center_code, low_code, high_code, depth) <= radius_limit


def _coordinate_holdout(object_id: str, x: int, y: int, class_name: str) -> bool:
    digest = hashlib.sha256(f"{object_id}:{x}:{y}:{class_name}".encode("utf-8")).digest()[0]
    return digest % 5 == 0


def _local_samples(source: dict, trimap: bytearray, width: int, height: int, center_x: int, center_y: int,
                   radius: int, object_id: str, class_value: int) -> list[tuple[float, float, tuple[int, int, int], bool]]:
    result = []
    x0, x1 = max(0, center_x - radius), min(width, center_x + radius + 1)
    y0, y1 = max(0, center_y - radius), min(height, center_y + radius + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            if trimap[y * width + x] != class_value:
                continue
            index = y * width + x
            rgb = _sample(source, x, y)[0:3]
            label = "foreground" if class_value == 255 else "background"
            result.append(((x - center_x) / radius, (y - center_y) / radius, rgb,
                           _coordinate_holdout(object_id, x, y, label)))
    return result


def _local_models(source: dict, trimap: bytearray, width: int, height: int, x: int, y: int, depth: int,
                  space: str, object_id: str, parameters: dict, known_colors: dict,
                  witness_work_budget: list[int] | None = None, deadline: float | None = None) -> dict:
    radius = parameters["radius"]
    foreground_samples = [] if known_colors.get("foreground") else _local_samples(source, trimap, width, height, x, y, radius, object_id, 255)
    background_samples = [] if known_colors.get("background") else _local_samples(source, trimap, width, height, x, y, radius, object_id, 0)
    model_name = parameters["model"]
    fit_attempts = []
    def fixed_model(label: str) -> dict:
        codes = _model_pixel(known_colors[label], y * width + x)
        return {"predictions": tuple(_float_work(code, depth, space) for code in codes),
                "uncertainty": (0.0, 0.0, 0.0), "model": "explicit-known-color", "reason": None}

    def fit(samples: list, label: str, requested_model: str) -> dict:
        result = _fit_local(samples, x, y, radius, depth, space, requested_model, parameters["minimum_samples"],
                            parameters["condition_limit"], parameters["maximum_holdout_error"], witness_work_budget,
                            deadline)
        fit_attempts.append({"label": label, "model": requested_model, "result": result})
        return result

    foreground = fixed_model("foreground") if known_colors.get("foreground") else fit(foreground_samples, "foreground", model_name)
    background = fixed_model("background") if known_colors.get("background") else fit(background_samples, "background", model_name)
    fallback_used = False
    if foreground.get("reason") or background.get("reason"):
        if parameters["fallback"] == "constant" and model_name == "affine":
            fallback_used = True
            foreground = fixed_model("foreground") if known_colors.get("foreground") else fit(foreground_samples, "foreground", "constant")
            background = fixed_model("background") if known_colors.get("background") else fit(background_samples, "background", "constant")
        if foreground.get("reason") or background.get("reason"):
            reason = foreground.get("reason") or background.get("reason")
            return {"reason": reason, "foreground": foreground, "background": background,
                    "fallback_used": fallback_used, "fit_attempts": fit_attempts}
    return {"foreground": foreground, "background": background, "fallback_used": fallback_used,
            "fit_attempts": fit_attempts}


def _validate_spec(spec: dict) -> tuple[str, str, dict]:
    required = {"schema", "object_map", "object_id", "trimap", "numeric_space", "space_authority", "method", "parameters"}
    _keys(spec, required, "layer extraction spec")
    if spec["schema"] != SPEC_SCHEMA:
        _fail("unsupported-extraction-spec", f"spec.schema must be {SPEC_SCHEMA}")
    object_id = spec["object_id"]
    if not isinstance(object_id, str) or not 1 <= len(object_id) <= 64 or any(ord(char) < 32 for char in object_id):
        _fail("invalid-extraction-spec", "object_id must be a bounded nonempty string")
    space = spec["numeric_space"]
    if space not in {"encoded", "linear-srgb"} or spec["space_authority"] not in {"user-confirmed", "agent-proposed"}:
        _fail("profile-unknown", "Extraction requires an explicit encoded or linear-sRGB space and its authority")
    method = spec["method"]
    params = spec["parameters"]
    if method == "known-fb-projection":
        params = _keys(params, {"foreground", "background"}, "known-fb-projection parameters")
    elif method == "supplied-alpha":
        required = {"background", "alpha", "alpha_origin", "alpha_uncertainty_radius"}
        optional = {"allow_inferred_alpha", "allow_inferred_color"}
        if not isinstance(params, dict) or not required.issubset(params) or set(params) - required - optional:
            _fail("invalid-extraction-spec", "supplied-alpha parameters have missing or unsupported fields")
        if params["alpha_origin"] not in {"pinned-layer-data", "geometry-prior"}:
            _fail("invalid-extraction-spec", "alpha_origin must be pinned-layer-data or geometry-prior")
        radius = _number(params["alpha_uncertainty_radius"], "alpha_uncertainty_radius", 0.0, 0.08)
        if params["alpha_origin"] == "pinned-layer-data" and radius != 0:
            _fail("invalid-extraction-spec", "pinned-layer-data must declare zero alpha uncertainty")
        if params["alpha_origin"] == "geometry-prior":
            if params.get("allow_inferred_alpha") is not True or params.get("allow_inferred_color") is not True:
                _fail("inference-not-authorized", "geometry-prior alpha requires explicit permission for inferred alpha and color")
        elif set(params) & optional:
            _fail("invalid-extraction-spec", "Inference permissions are only valid with geometry-prior alpha")
        params["alpha_uncertainty_radius"] = radius
    elif method == "local-trusted-projection":
        required = {"model", "radius", "minimum_samples", "condition_limit", "fallback", "maximum_holdout_error", "allow_inferred_alpha", "allow_inferred_color"}
        optional = {"foreground", "background"}
        if not isinstance(params, dict) or not required.issubset(params) or set(params) - required - optional:
            _fail("invalid-extraction-spec", "local-trusted-projection parameters have missing or unsupported fields")
        if "foreground" in params and "background" in params:
            _fail("invalid-extraction-spec", "Local-trusted projection accepts at most one explicit color override; use known-fb-projection when both are known")
        if any(label in params and params[label] is None for label in optional):
            _fail("invalid-extraction-spec", "An explicit local color override cannot be null")
        if params["model"] not in {"constant", "affine"} or params["fallback"] not in {"abstain", "constant"}:
            _fail("invalid-extraction-spec", "Local model and fallback must be explicit supported values")
        params["radius"] = _integer(params["radius"], "radius", 1, 16)
        params["minimum_samples"] = _integer(params["minimum_samples"], "minimum_samples", 4, 256)
        if _number(params["condition_limit"], "condition_limit", 1.0, 1000.0) != 1000.0:
            _fail("invalid-extraction-spec", "B2 preregisters a local condition limit of exactly 1000")
        if _number(params["maximum_holdout_error"], "maximum_holdout_error", 0.0, 0.04) != 0.04:
            _fail("invalid-extraction-spec", "B2 preregisters a local maximum holdout error of exactly 0.04")
        if params["allow_inferred_alpha"] is not True or params["allow_inferred_color"] is not True:
            _fail("inference-not-authorized", "Local extraction requires explicit permission for inferred alpha and color")
    else:
        _fail("unsupported-extraction-method", "Supported methods are known-fb-projection, supplied-alpha, and local-trusted-projection")
    return object_id, method, params


def _preflight_png(root: Path, reference: object, label: str, expected_dimensions: tuple[int, int] | None = None,
                   expected_depth: int | None = None, expected_type: set[int] | None = None) -> dict:
    ref = _keys(reference, {"path", "sha256"}, f"{label} reference")
    path_value, digest = ref["path"], ref["sha256"]
    if not isinstance(path_value, str) or not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        _fail("invalid-extraction-spec", f"{label} reference must contain a relative path and lowercase SHA-256")
    path = checked_path(root, path_value)
    size = path.stat().st_size
    if size > MAX_INPUT_BYTES:
        _fail("limit-exceeded", f"{label} exceeds the per-file PNG input limit")
    with path.open("rb") as handle:
        header = handle.read(33)
    if len(header) != 33 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR" or int.from_bytes(header[8:12], "big") != 13:
        _fail("invalid-extraction-input", f"{label} is not a standard PNG with an IHDR first")
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    depth, color_type, compression, filtering, interlace = header[24:29]
    if not 1 <= width <= MAX_CANVAS or not 1 <= height <= MAX_CANVAS or width * height > MAX_PIXELS:
        _fail("limit-exceeded", f"{label} dimensions exceed the 2048-side or 4,194,304-pixel bound")
    if expected_dimensions is not None and (width, height) != expected_dimensions:
        _fail("invalid-extraction-input", f"{label} dimensions must match the identity-registered object canvas")
    if depth not in {8, 16} or color_type not in {2, 6} or compression != 0 or filtering != 0 or interlace != 0:
        _fail("unsupported-extraction-input", f"{label} must be noninterlaced standard RGB/RGBA PNG at 8/16-bit depth")
    if expected_depth is not None and depth != expected_depth:
        _fail("incompatible-samples", f"{label} native bit depth must match the source composite")
    if expected_type is not None and color_type not in expected_type:
        _fail("invalid-extraction-input", f"{label} PNG color type is outside its declared data contract")
    channels = 3 if color_type == 2 else 4
    return {"path": path_value, "bytes": size, "width": width, "height": height, "depth": depth,
            "color_type": color_type, "decoded_bytes": width * height * channels * (depth // 8)}


def _preflight_inputs(root: Path, spec: dict, parameters: dict, method: str, object_map: dict,
                      canvas: tuple[int, int], spec_bytes: int, object_map_bytes: int) -> dict:
    width, height = canvas
    refs = [(object_map["source"], "opaque source composite", {2, 6}, None),
            (spec["trimap"], "trimap", {2}, 8)]
    if method == "known-fb-projection":
        colors = (parameters["foreground"], parameters["background"])
        for label, color in zip(("known foreground", "known background"), colors):
            if color is not None and isinstance(color, dict) and color.get("kind") == "aligned-image":
                refs.append((color.get("source"), label, {2, 6}, None))
    elif method == "supplied-alpha":
        background = parameters["background"]
        if isinstance(background, dict) and background.get("kind") == "aligned-image":
            refs.append((background.get("source"), "known background", {2, 6}, None))
        refs.append((parameters["alpha"], "supplied alpha", {2}, None))
    else:
        for label in ("foreground", "background"):
            color = parameters.get(label)
            if isinstance(color, dict) and color.get("kind") == "aligned-image":
                refs.append((color.get("source"), f"known {label}", {2, 6}, None))
    records = []
    source_depth = None
    for index, (ref, label, types, depth) in enumerate(refs):
        record = _preflight_png(root, ref, label, (width, height), depth, types)
        if index == 0:
            source_depth = record["depth"]
            if source_depth not in {8, 16}:
                _fail("unsupported-extraction-input", "Source native depth must be 8 or 16")
        elif record["depth"] != 8 and label == "trimap":
            _fail("invalid-trimap", "Trimap must be 8-bit RGB data")
        elif label in {"known foreground", "known background", "supplied alpha"} and record["depth"] != source_depth:
            _fail("incompatible-samples", f"{label} native sample depth must match the source composite")
        records.append(record)
    pixels = width * height
    encoded_bytes = spec_bytes + object_map_bytes + sum(record["bytes"] for record in records)
    decoded_bytes = sum(record["decoded_bytes"] for record in records)
    output_raw_bytes = pixels * (7 * (source_depth // 8) + 15)
    estimated_peak = 3 * (encoded_bytes + decoded_bytes) + 2 * output_raw_bytes + 2 * 1024 * 1024
    if encoded_bytes > MAX_AGGREGATE_INPUT_BYTES:
        _fail("limit-exceeded", "Pinned extraction inputs exceed the 128 MiB aggregate encoded-input bound")
    if estimated_peak > MAX_WORKING_BYTES:
        _fail("limit-exceeded", "Preflight extraction memory estimate exceeds the 512 MiB bound",
              {"estimated_bytes": estimated_peak, "maximum_bytes": MAX_WORKING_BYTES})
    if output_raw_bytes + MAX_REPORT_BYTES > MAX_PUBLISHED_BYTES:
        _fail("limit-exceeded", "Extraction output preflight exceeds the 96 MiB publication bound")
    return {"records": records, "source_depth": source_depth, "encoded_bytes": encoded_bytes,
            "decoded_bytes": decoded_bytes, "estimated_peak_bytes": estimated_peak}


def layer_extract_operation(root: Path, request: dict) -> dict:
    if not isinstance(request, dict) or set(request) != {"spec", "directory"}:
        _fail("malformed-request", "image.layer-extract.v1 requires only inputs.spec and outputs.directory")
    started = time.monotonic()
    deadline = started + MAX_OPERATION_SECONDS
    spec_path, spec_bytes = _read_spec_bytes(root, request["spec"])
    spec = _parse_json(spec_bytes, "layer extraction spec")
    object_id, method, parameters = _validate_spec(spec)
    object_map, object_map_path, object_map_hash, object_map_bytes = _object_map(root, spec["object_map"], deadline)
    selected = [item for item in object_map["objects"] if item["id"] == object_id]
    if len(selected) != 1:
        _fail("invalid-object-map", "object_id must select exactly one declared B1 object")
    object_declaration = selected[0]
    if object_declaration["authority"] == "unknown":
        _fail("authority-unknown", "Layer extraction requires a declared user-confirmed or agent-proposed object authority")
    if object_map["registration"]["dx"] != 0 or object_map["registration"]["dy"] != 0:
        _fail("unsupported-registration", "B2 extraction accepts only explicit identity registration")
    width, height = object_map["canvas"]["width"], object_map["canvas"]["height"]
    preflight = _preflight_inputs(root, spec, parameters, method, object_map, (width, height), len(spec_bytes), object_map_bytes)
    source = _png(root, object_map["source"], "opaque source composite", "invalid-extraction-source",
                  expected_depth=preflight["source_depth"], expected_dimensions=(width, height), deadline=deadline, max_sample_bytes=MAX_WORKING_BYTES,
                  max_metadata_bytes=MAX_RETAINED_METADATA_BYTES)
    if source["facts"]["bit_depth"] not in {8, 16} or source["facts"]["trns_chunk"] or source["facts"]["fully_opaque"] is not True:
        _fail("invalid-extraction-source", "Source composite must be opaque standard RGB/RGBA at native 8/16-bit depth")
    _validate_srgb_record(source, "opaque source composite")
    depth = source["facts"]["bit_depth"]
    source["relative_path"] = object_map["source"]["path"]
    trimap = _parse_trimap(root, spec["trimap"], width, height, deadline)
    trimap["relative_path"] = spec["trimap"]["path"]
    pixel_count = width * height
    unknown_count = sum(value == 128 for value in trimap["values"])
    if unknown_count > MAX_UNKNOWN_PIXELS:
        _fail("limit-exceeded", "Requested unknown region exceeds the fixed 1,048,576-pixel limit", {"unknown_pixels": unknown_count})
    color_models: dict[str, dict | None] = {}
    alpha_record = None
    local_work = 0
    local_witness_work_budget = [MAX_LOCAL_WORK, 0]
    if method == "known-fb-projection":
        color_models["foreground"] = _parse_color(root, parameters["foreground"], "known foreground", width, height, depth, spec["numeric_space"], deadline, allow_missing=True)
        color_models["background"] = _parse_color(root, parameters["background"], "known background", width, height, depth, spec["numeric_space"], deadline)
    elif method == "supplied-alpha":
        color_models["background"] = _parse_color(root, parameters["background"], "known background", width, height, depth, spec["numeric_space"], deadline)
        alpha_record = _parse_alpha(root, parameters["alpha"], width, height, depth, deadline)
        alpha_record["relative_path"] = parameters["alpha"]["path"]
    else:
        for label in ("foreground", "background"):
            if parameters.get(label) is not None:
                color_models[label] = _parse_color(root, parameters[label], f"known {label}", width, height,
                                                   preflight["source_depth"], spec["numeric_space"], deadline)
        if not unknown_count:
            pass
        local_scan_count = sum(label not in color_models for label in ("foreground", "background"))
        local_work = unknown_count * (2 * parameters["radius"] + 1) ** 2 * local_scan_count
        if local_work > MAX_LOCAL_WORK:
            _fail("limit-exceeded", "Local extraction exceeds the fixed 50,000,000 neighborhood-visit bound", {"work_units": local_work, "maximum": MAX_LOCAL_WORK})
        local_witness_work_budget[0] = MAX_LOCAL_WORK - local_work
    input_records = [source, trimap, *[value["record"] for value in color_models.values() if value and value["kind"] == "aligned-image"]]
    if alpha_record:
        input_records.append(alpha_record)
    input_bytes = object_map_bytes + len(spec_bytes) + sum(record["input_bytes"] for record in input_records)
    metadata_bytes = sum(record["metadata_bytes"] for record in input_records)
    if input_bytes > MAX_AGGREGATE_INPUT_BYTES or metadata_bytes > MAX_RETAINED_METADATA_BYTES:
        _fail("limit-exceeded", "Extraction inputs exceed the aggregate encoded-input or metadata bound")
    sample_bytes = sum(len(record["samples"]) for record in input_records)
    output_sample_bytes = pixel_count * (7 * (depth // 8) + 15)
    estimated_peak = 3 * (input_bytes + sample_bytes) + 2 * output_sample_bytes + metadata_bytes + 2 * 1024 * 1024
    if estimated_peak > MAX_WORKING_BYTES:
        _fail("limit-exceeded", "Estimated simultaneous extraction buffers exceed the 512 MiB bound", {"estimated_bytes": estimated_peak, "maximum_bytes": MAX_WORKING_BYTES})
    if pixel_count * 7 * (depth // 8) + pixel_count * 15 + MAX_REPORT_BYTES > MAX_PUBLISHED_BYTES:
        _fail("limit-exceeded", "Extraction outputs could exceed the 96 MiB publication bound")

    for label, model in color_models.items():
        if model and model["kind"] == "aligned-image":
            model["record"]["relative_path"] = parameters[label]["source"]["path"]
            _validate_space([source, model["record"]], "linear-srgb" if spec["numeric_space"] == "linear-srgb" else "encoded")
    if method in {"known-fb-projection", "local-trusted-projection"}:
        _validate_declared_endpoint(source, trimap["values"], color_models.get("foreground"), 255,
                                    "foreground", deadline)
        _validate_declared_endpoint(source, trimap["values"], color_models.get("background"), 0,
                                    "background", deadline)
    if alpha_record is not None:
        _validate_declared_endpoint(source, trimap["values"], color_models.get("background"), 0,
                                    "background", deadline)
        _validate_supplied_alpha_constraints(source, trimap["values"], alpha_record["values"],
                                             color_models["background"], parameters["alpha_uncertainty_radius"],
                                             depth, spec["numeric_space"], deadline)

    _check_time(deadline)
    layer_samples = bytearray(pixel_count * 4 * (depth // 8))
    alpha_intervals = bytearray(pixel_count * 3 * (depth // 8))
    alpha_provenance = bytearray(pixel_count * 3)
    color_provenance = bytearray(pixel_count * 3)
    applicability = bytearray(pixel_count * 3)
    uncertainty = bytearray(pixel_count * 3)
    reason_map = bytearray(pixel_count * 3)
    counts = {"scope_pixels": 0, "outside_scope_pixels": 0, "eligible_unknown_pixels": unknown_count,
              "resolved_unknown_pixels": 0, "unknown_alpha_pixels": 0, "unknown_color_pixels": 0,
              "resolved_alpha_pixels": 0, "resolved_color_pixels": 0, "alpha_only_pixels": 0,
              "inferred_alpha_pixels": 0, "inferred_color_pixels": 0, "derived_alpha_pixels": 0,
              "derived_color_pixels": 0, "measured_alpha_pixels": 0, "measured_color_pixels": 0,
              "zero_alpha_color_not_applicable_pixels": 0, "abstained_unknown_pixels": 0}
    reason_counts = {name: 0 for name in REASONS}
    maximum_alpha_radius: float | None = None
    maximum_color_radius: float | None = None
    maximum_premultiplied_radius: float | None = None
    local_diagnostics = {"sample_counts": {"foreground": {"total": 0, "minimum": None, "maximum": 0},
                                            "background": {"total": 0, "minimum": None, "maximum": 0}},
                         "maximum_holdout_residual": 0.0, "maximum_condition_estimate": 0.0,
                         "maximum_prediction_leverage": 0.0,
                         "maximum_prediction_l1_norm": 0.0,
                         "fit_bin_witness_attempts": 0,
                         "fit_bin_witnesses_verified": 0,
                         "fit_bin_conditional_fits_accepted": 0,
                         "fit_bin_witness_work_units": 0,
                         "maximum_fit_bin_quantization_influence": 0.0,
                         "maximum_fit_bin_residual_envelope": 0.0,
                         "maximum_fit_bin_candidate_uncertainty": 0.0,
                         "maximum_prediction_uncertainty": 0.0,
                         "maximum_local_fit_residual": 0.0,
                         "maximum_fit_residual": 0.0,
                         "fit_failure_counts": {name: 0 for name in REASONS},
                         "fallback_pixels": 0, "fitted_pixels": 0}
    maximum_code = (1 << depth) - 1
    for index, trimap_value in enumerate(trimap["values"]):
        if index % max(1, width * 4) == 0:
            _check_time(deadline)
        x, y = index % width, index // width
        if trimap_value == 64:
            counts["outside_scope_pixels"] += 1
            reason_counts["outside-scope"] += 1
            _set_map(reason_map, index, REASONS["outside-scope"])
            _set_map(uncertainty, index, 0)
            continue
        counts["scope_pixels"] += 1
        if trimap_value == 0:
            _set_map(applicability, index, 3)
            _set_map(alpha_provenance, index, PROVENANCE["derived"])
            counts["derived_alpha_pixels"] += 1
            counts["zero_alpha_color_not_applicable_pixels"] += 1
            _write_alpha_interval(alpha_intervals, index, (0, 0, 0), depth)
            _set_map(uncertainty, index, 0)
            continue
        if trimap_value == 255:
            _set_map(applicability, index, 7)
            _set_map(alpha_provenance, index, PROVENANCE["derived"])
            _set_map(color_provenance, index, PROVENANCE["measured"])
            _store_samples(layer_samples, index, (*_sample(source, x, y)[0:3], maximum_code), depth)
            _write_alpha_interval(alpha_intervals, index, (maximum_code, maximum_code, maximum_code), depth)
            _set_map(uncertainty, index, 0)
            counts["derived_alpha_pixels"] += 1
            counts["measured_color_pixels"] += 1
            continue

        _set_map(applicability, index, 7)
        composite = _sample(source, x, y)[0:3]
        resolved = False
        supplied_alpha_known = False
        alpha_low: Fraction | float | None = None
        alpha_high: Fraction | float | None = None
        alpha_center: Fraction | float | None = None
        exact_supplied_interval: tuple[int, int] | None = None
        rgb_output: tuple[int, int, int] | None = None
        color_radius: float | None = None
        alpha_origin = None
        color_origin = None
        alpha_only_zero = False
        reason = "unidentifiable"

        if method == "known-fb-projection":
            foreground_model = color_models["foreground"]
            if foreground_model is None:
                reason = "underdetermined"
            else:
                foreground = _model_pixel(foreground_model, index)
                background = _model_pixel(color_models["background"], index)
                interval = _known_interval(composite, foreground, background, depth, spec["numeric_space"])
                if isinstance(interval, str):
                    reason = interval
                else:
                    alpha_low, alpha_high = interval
                    candidate = (alpha_low + alpha_high) / 2
                    alpha_code = _code(candidate, depth)
                    alpha_center = Fraction(alpha_code, maximum_code) if spec["numeric_space"] == "encoded" else alpha_code / maximum_code
                    numeric_allowance = 0.0 if spec["numeric_space"] == "encoded" else 1e-12
                    alpha_radius = max(float(alpha_center - alpha_low), float(alpha_high - alpha_center)) + numeric_allowance
                    if alpha_radius > 0.02:
                        reason = "uncertainty-exceeded"
                    else:
                        rgb_output = foreground
                        color_radius = 0.0
                        resolved = True
                        reason = "none"
                        alpha_origin = "derived"
        elif method == "supplied-alpha":
            alpha_code = alpha_record["values"][index]
            alpha_value = alpha_code / maximum_code
            alpha_radius_input = parameters["alpha_uncertainty_radius"]
            alpha_low = max(0.0, alpha_value - alpha_radius_input)
            alpha_high = min(1.0, alpha_value + alpha_radius_input)
            alpha_center = alpha_value
            if alpha_radius_input == 0:
                exact_supplied_interval = (alpha_code, alpha_code)
            supplied_alpha_known = True
            background = _model_pixel(color_models["background"], index)
            if alpha_code == 0 and alpha_radius_input == 0:
                _set_map(applicability, index, 3)
                provenance = PROVENANCE["inferred"] if parameters["alpha_origin"] == "geometry-prior" else PROVENANCE["measured"]
                _set_map(alpha_provenance, index, provenance)
                zero_interval = (alpha_code, alpha_code, alpha_code)
                _write_alpha_interval(alpha_intervals, index, zero_interval, depth)
                alpha_radius_report = max(alpha_code - zero_interval[0], zero_interval[2] - alpha_code) / maximum_code
                _set_uncertainty(uncertainty, index, alpha_radius_report, 0.0, 0.0)
                counts["resolved_unknown_pixels"] += 1
                counts["resolved_alpha_pixels"] += 1
                counts["zero_alpha_color_not_applicable_pixels"] += 1
                counts["measured_alpha_pixels"] += int(provenance == PROVENANCE["measured"])
                counts["inferred_alpha_pixels"] += int(provenance == PROVENANCE["inferred"])
                maximum_alpha_radius = alpha_radius_report if maximum_alpha_radius is None else max(maximum_alpha_radius, alpha_radius_report)
                _set_map(reason_map, index, REASONS["none"])
                reason_counts["none"] += 1
                continue
            if not _supplied_alpha_composite_feasible(composite, background, float(alpha_low), float(alpha_high), depth,
                                                      spec["numeric_space"]):
                reason = "model-residual"
            elif alpha_low <= 0:
                reason = "uncertainty-exceeded"
            else:
                channel_ranges = []
                gamut = False
                for c_code, b_code in zip(composite, background):
                    c_low, c_high = _sample_bin(c_code, depth, spec["numeric_space"])
                    b_value = _sample_work(b_code, depth, spec["numeric_space"])
                    candidates = [b_value + (c_value - b_value) / a_value
                                  for c_value, a_value in itertools.product((c_low, c_high), (alpha_low, alpha_high))]
                    lower, upper = min(candidates), max(candidates)
                    feasible_lower, feasible_upper = max(0.0, lower), min(1.0, upper)
                    if feasible_lower > feasible_upper + 1e-12:
                        gamut = True
                    channel_ranges.append((feasible_lower, feasible_upper))
                if gamut:
                    reason = "gamut-violation"
                else:
                    output_colors = []
                    max_radius = 0.0
                    for channel, (c_code, b_code) in enumerate(zip(composite, background)):
                        c_value = _sample_work(c_code, depth, spec["numeric_space"])
                        b_value = _sample_work(b_code, depth, spec["numeric_space"])
                        lower, upper = channel_ranges[channel]
                        estimate = b_value + (c_value - b_value) / alpha_value
                        estimate = min(upper, max(lower, float(estimate)))
                        output_code = _output_rgb_code(estimate, depth, spec["numeric_space"])
                        output_work = _sample_work(output_code, depth, spec["numeric_space"])
                        max_radius = max(max_radius, abs(float(output_work - lower)), abs(float(upper - output_work)))
                        output_colors.append(output_code)
                    if max_radius > 0.08:
                        reason = "uncertainty-exceeded"
                    else:
                        rgb_output = tuple(output_colors)
                        color_radius = max_radius
                        resolved = True
                        alpha_origin = "inferred" if parameters["alpha_origin"] == "geometry-prior" else "measured"
                        color_origin = "inferred" if parameters["alpha_origin"] == "geometry-prior" else "derived"
                        reason = "none"
        else:
            local = _local_models(source, trimap["values"], width, height, x, y, depth, spec["numeric_space"], object_id,
                                  parameters, color_models, local_witness_work_budget, deadline)
            for label in ("foreground", "background"):
                fit_result = local[label]
                if "sample_count" in fit_result:
                    summary = local_diagnostics["sample_counts"][label]
                    sample_count = fit_result["sample_count"]
                    summary["total"] += sample_count
                    summary["minimum"] = sample_count if summary["minimum"] is None else min(summary["minimum"], sample_count)
                    summary["maximum"] = max(summary["maximum"], sample_count)
                if fit_result.get("reason"):
                    local_diagnostics["fit_failure_counts"][fit_result["reason"]] += 1
                if "holdout_maximum_residual" in fit_result:
                    local_diagnostics["maximum_holdout_residual"] = max(local_diagnostics["maximum_holdout_residual"], fit_result["holdout_maximum_residual"])
                if "condition_estimate" in fit_result:
                    local_diagnostics["maximum_condition_estimate"] = max(local_diagnostics["maximum_condition_estimate"], fit_result["condition_estimate"])
                if "prediction_leverage" in fit_result:
                    local_diagnostics["maximum_prediction_leverage"] = max(
                        local_diagnostics["maximum_prediction_leverage"], fit_result["prediction_leverage"])
                if "prediction_l1_norm" in fit_result:
                    local_diagnostics["maximum_prediction_l1_norm"] = max(
                        local_diagnostics["maximum_prediction_l1_norm"], fit_result["prediction_l1_norm"])
                if fit_result.get("uncertainty_model") == "fit-bin-compatible-conditional":
                    local_diagnostics["fit_bin_conditional_fits_accepted"] += 1
                if fit_result.get("fit_bin_quantization_influence") is not None:
                    local_diagnostics["maximum_fit_bin_quantization_influence"] = max(
                        local_diagnostics["maximum_fit_bin_quantization_influence"],
                        max(fit_result["fit_bin_quantization_influence"]))
                if fit_result.get("fit_bin_residual_envelope") is not None:
                    local_diagnostics["maximum_fit_bin_residual_envelope"] = max(
                        local_diagnostics["maximum_fit_bin_residual_envelope"],
                        max(fit_result["fit_bin_residual_envelope"]))
                if fit_result.get("fit_bin_candidate_uncertainty") is not None:
                    local_diagnostics["maximum_fit_bin_candidate_uncertainty"] = max(
                        local_diagnostics["maximum_fit_bin_candidate_uncertainty"],
                        max(fit_result["fit_bin_candidate_uncertainty"]))
                if "prediction_uncertainty" in fit_result:
                    local_diagnostics["maximum_prediction_uncertainty"] = max(
                        local_diagnostics["maximum_prediction_uncertainty"], max(fit_result["prediction_uncertainty"]))
                if "local_fit_residual_maximum" in fit_result:
                    local_diagnostics["maximum_local_fit_residual"] = max(
                        local_diagnostics["maximum_local_fit_residual"], fit_result["local_fit_residual_maximum"])
                if "fit_residual_maximum" in fit_result:
                    local_diagnostics["maximum_fit_residual"] = max(
                        local_diagnostics["maximum_fit_residual"], fit_result["fit_residual_maximum"])
            for attempt in local.get("fit_attempts", []):
                witness_result = attempt["result"].get("fit_bin_witness", {})
                if witness_result.get("status") not in {None, "not-attempted"}:
                    local_diagnostics["fit_bin_witness_attempts"] += 1
                    local_diagnostics["fit_bin_witness_work_units"] += witness_result.get("work_units", 0)
                    if witness_result.get("status") == "verified":
                        local_diagnostics["fit_bin_witnesses_verified"] += 1
            if local.get("fallback_used"):
                local_diagnostics["fallback_pixels"] += 1
            if local.get("reason"):
                reason = local["reason"]
            else:
                local_diagnostics["fitted_pixels"] += 1
                foreground = local["foreground"]["predictions"]
                background = local["background"]["predictions"]
                f_errors = local["foreground"]["uncertainty"]
                b_errors = local["background"]["uncertainty"]
                local_interval = _local_alpha_interval(composite, foreground, background, f_errors, b_errors, depth, spec["numeric_space"])
                if isinstance(local_interval, str):
                    reason = local_interval
                else:
                    alpha_low, alpha_high = local_interval
                    projection_numerator = 0.0
                    projection_denominator = 0.0
                    for channel, c_code in enumerate(composite):
                        c_value = float(_sample_work(c_code, depth, spec["numeric_space"]))
                        delta = foreground[channel] - background[channel]
                        projection_numerator += delta * (c_value - background[channel])
                        projection_denominator += delta * delta
                    if projection_denominator <= 1e-24:
                        reason = "unidentifiable"
                    else:
                        projection_estimate = projection_numerator / projection_denominator
                        alpha_center = min(float(alpha_high), max(float(alpha_low), projection_estimate))
                        alpha_code = _code(alpha_center, depth)
                        alpha_center = alpha_code / maximum_code
                        alpha_radius = max(abs(alpha_center - alpha_low), abs(alpha_high - alpha_center))
                        output_colors = tuple(_output_rgb_code(value, depth, spec["numeric_space"]) for value in foreground)
                        color_radius = max(f_errors[channel] + abs(float(_sample_work(output_colors[channel], depth, spec["numeric_space"])) - foreground[channel])
                                           for channel in range(3))
                        if math.sqrt(sum((foreground[c] - background[c]) ** 2 for c in range(3))) < 0.05:
                            reason = "unidentifiable"
                        elif alpha_radius > 0.08 or color_radius > 0.08:
                            reason = "uncertainty-exceeded"
                        elif any(value < -1e-12 or value > 1 + 1e-12 for value in foreground):
                            reason = "gamut-violation"
                        else:
                            rgb_output = output_colors
                            resolved = True
                            reason = "none"
                            alpha_origin = "inferred"
                            color_origin = "derived" if color_models.get("foreground") else "inferred"

        if resolved and method in {"known-fb-projection", "local-trusted-projection"}:
            assert alpha_low is not None and alpha_high is not None and alpha_center is not None
            alpha_code = _code(alpha_center, depth)
            low_code = _floor_code(alpha_low, depth)
            high_code = _ceil_code(alpha_high, depth)
            serialized_radius = _serialized_alpha_radius(alpha_code, low_code, high_code, depth)
            radius_limit = 0.02 if method == "known-fb-projection" else 0.08
            if not _serialized_alpha_within_limit(alpha_code, low_code, high_code, depth, radius_limit):
                resolved = False
                reason = "uncertainty-exceeded"
            elif alpha_code == 0:
                resolved = False
                alpha_only_zero = True
                reason = "unidentifiable"

        _set_map(reason_map, index, REASONS[reason])
        reason_counts[reason] += 1
        if resolved:
            assert alpha_low is not None and alpha_high is not None and alpha_center is not None and rgb_output is not None
            alpha_code = (alpha_record["values"][index] if method == "supplied-alpha" else _code(alpha_center, depth))
            _store_samples(layer_samples, index, (*rgb_output, alpha_code), depth)
            low_code, high_code = (exact_supplied_interval if exact_supplied_interval is not None else
                                   (_floor_code(alpha_low, depth), _ceil_code(alpha_high, depth)))
            _write_alpha_interval(alpha_intervals, index, (low_code, alpha_code, high_code), depth)
            counts["resolved_unknown_pixels"] += 1
            counts["resolved_alpha_pixels"] += 1
            counts["resolved_color_pixels"] += 1
            if alpha_origin == "inferred":
                _set_map(alpha_provenance, index, PROVENANCE["inferred"])
                counts["inferred_alpha_pixels"] += 1
                if color_origin == "derived":
                    _set_map(color_provenance, index, PROVENANCE["derived"])
                    counts["derived_color_pixels"] += 1
                else:
                    _set_map(color_provenance, index, PROVENANCE["inferred"])
                    counts["inferred_color_pixels"] += 1
            elif method == "supplied-alpha":
                alpha_code_value = alpha_record["values"][index]
                provenance = PROVENANCE["measured"] if parameters["alpha_origin"] == "pinned-layer-data" else PROVENANCE["inferred"]
                _set_map(alpha_provenance, index, provenance)
                color_provenance_value = (PROVENANCE["derived"] if parameters["alpha_origin"] == "pinned-layer-data"
                                          else PROVENANCE["inferred"])
                _set_map(color_provenance, index, color_provenance_value)
                counts["measured_alpha_pixels"] += int(provenance == PROVENANCE["measured"])
                counts["inferred_alpha_pixels"] += int(provenance == PROVENANCE["inferred"])
                counts["derived_color_pixels"] += int(color_provenance_value == PROVENANCE["derived"])
                counts["inferred_color_pixels"] += int(color_provenance_value == PROVENANCE["inferred"])
                alpha_radius_report = max(alpha_code_value / maximum_code - float(alpha_low), float(alpha_high) - alpha_code_value / maximum_code)
                maximum_alpha_radius = alpha_radius_report if maximum_alpha_radius is None else max(maximum_alpha_radius, alpha_radius_report)
            else:
                _set_map(alpha_provenance, index, PROVENANCE["derived"])
                _set_map(color_provenance, index, PROVENANCE["derived"])
                counts["derived_alpha_pixels"] += 1
                counts["derived_color_pixels"] += 1
            alpha_radius_report = max(abs(alpha_code - low_code), abs(high_code - alpha_code)) / maximum_code
            maximum_alpha_radius = alpha_radius_report if maximum_alpha_radius is None else max(maximum_alpha_radius, alpha_radius_report)
            color_radius_value = color_radius or 0.0
            maximum_color_radius = color_radius_value if maximum_color_radius is None else max(maximum_color_radius, color_radius_value)
            premultiplied_radius = alpha_radius_report + (float(alpha_code) / maximum_code) * (color_radius or 0.0)
            maximum_premultiplied_radius = premultiplied_radius if maximum_premultiplied_radius is None else max(maximum_premultiplied_radius, premultiplied_radius)
            _set_uncertainty(uncertainty, index, alpha_radius_report, premultiplied_radius, color_radius)
        else:
            if alpha_only_zero:
                alpha_code = _code(alpha_center, depth)
                low_code = _floor_code(alpha_low, depth)
                high_code = _ceil_code(alpha_high, depth)
                alpha_radius_report = max(alpha_code - low_code, high_code - alpha_code) / maximum_code
                _store_samples(layer_samples, index, (0, 0, 0, alpha_code), depth)
                _write_alpha_interval(alpha_intervals, index, (low_code, alpha_code, high_code), depth)
                _set_map(alpha_provenance, index, PROVENANCE["inferred"] if method == "local-trusted-projection" else PROVENANCE["derived"])
                counts["resolved_alpha_pixels"] += 1
                if high_code == 0:
                    _set_map(applicability, index, 3)
                    counts["resolved_unknown_pixels"] += 1
                    counts["zero_alpha_color_not_applicable_pixels"] += 1
                    _set_uncertainty(uncertainty, index, alpha_radius_report, 0.0, 0.0)
                    maximum_premultiplied_radius = 0.0 if maximum_premultiplied_radius is None else maximum_premultiplied_radius
                else:
                    _set_map(applicability, index, 7)
                    counts["alpha_only_pixels"] += 1
                    counts["unknown_color_pixels"] += 1
                    counts["abstained_unknown_pixels"] += 1
                    _set_uncertainty(uncertainty, index, alpha_radius_report, None, None)
                if method == "local-trusted-projection":
                    counts["inferred_alpha_pixels"] += 1
                else:
                    counts["derived_alpha_pixels"] += 1
                maximum_alpha_radius = alpha_radius_report if maximum_alpha_radius is None else max(maximum_alpha_radius, alpha_radius_report)
            elif method == "supplied-alpha" and supplied_alpha_known:
                alpha_code = alpha_record["values"][index]
                low_code, high_code = (exact_supplied_interval if exact_supplied_interval is not None else
                                       (_floor_code(alpha_low, depth), _ceil_code(alpha_high, depth)))
                _store_samples(layer_samples, index, (0, 0, 0, alpha_code), depth)
                _write_alpha_interval(alpha_intervals, index, (low_code, alpha_code, high_code), depth)
                alpha_provenance_value = (PROVENANCE["measured"] if parameters["alpha_origin"] == "pinned-layer-data"
                                          else PROVENANCE["inferred"])
                _set_map(alpha_provenance, index, alpha_provenance_value)
                alpha_radius_report = max(alpha_code - low_code, high_code - alpha_code) / maximum_code
                counts["resolved_alpha_pixels"] += 1
                if high_code == 0:
                    _set_map(applicability, index, 3)
                    counts["resolved_unknown_pixels"] += 1
                    counts["zero_alpha_color_not_applicable_pixels"] += 1
                    _set_uncertainty(uncertainty, index, alpha_radius_report, 0.0, 0.0)
                    maximum_premultiplied_radius = 0.0 if maximum_premultiplied_radius is None else maximum_premultiplied_radius
                else:
                    _set_map(applicability, index, 7)
                    counts["alpha_only_pixels"] += 1
                    counts["unknown_color_pixels"] += 1
                    counts["abstained_unknown_pixels"] += 1
                    _set_uncertainty(uncertainty, index, alpha_radius_report, None, None)
                counts["measured_alpha_pixels"] += int(alpha_provenance_value == PROVENANCE["measured"])
                counts["inferred_alpha_pixels"] += int(alpha_provenance_value == PROVENANCE["inferred"])
                maximum_alpha_radius = alpha_radius_report if maximum_alpha_radius is None else max(maximum_alpha_radius, alpha_radius_report)
            else:
                counts["abstained_unknown_pixels"] += 1
                counts["unknown_alpha_pixels"] += 1
                counts["unknown_color_pixels"] += 1
                _set_map(uncertainty, index, 254)

    combined_local_work = local_work + local_witness_work_budget[1]
    if combined_local_work > MAX_LOCAL_WORK:
        _fail("limit-exceeded", "Local extraction exceeded the shared neighborhood and fit-witness work bound",
              {"work_units": combined_local_work, "maximum": MAX_LOCAL_WORK})
    if method == "local-trusted-projection" and local_diagnostics["fit_bin_witness_work_units"] != local_witness_work_budget[1]:
        _fail("internal-error", "Local fit-witness work accounting does not match the shared operation budget")
    inferred_total = counts["inferred_alpha_pixels"] + counts["inferred_color_pixels"]
    has_unknown = counts["unknown_alpha_pixels"] > 0 or counts["unknown_color_pixels"] > 0
    requires_review = inferred_total > 0 or object_declaration["authority"] != "user-confirmed" or spec["space_authority"] != "user-confirmed"
    partial = has_unknown or requires_review
    status = "partial" if partial else "succeeded"
    metadata = [(b"sRGB", b"\x00")]
    _check_time(deadline)
    layer_png, layer_facts = _checked_png(width, height, depth, 6, bytes(layer_samples), metadata, "Extracted layer", deadline)
    interval_png, interval_facts = _checked_png(width, height, depth, 2, bytes(alpha_intervals), [], "Alpha interval map", deadline)
    map_pngs = {}
    for name, values in (("alpha-provenance.png", alpha_provenance), ("color-provenance.png", color_provenance),
                         ("applicability.png", applicability), ("uncertainty.png", uncertainty), ("reason.png", reason_map)):
        map_pngs[name], _ = _checked_png(width, height, 8, 2, bytes(values), [], name, deadline)
    output_records = {
        "layer.png": layer_png,
        "alpha-interval.png": interval_png,
        **map_pngs,
    }
    file_records = [{"path": name, "sha256": sha256_bytes(data), "bytes": len(data)} for name, data in sorted(output_records.items())]
    inputs_report = {
        "spec": {"path": spec_path, "sha256": sha256_bytes(spec_bytes), "bytes": len(spec_bytes)},
        "object_map": {"path": object_map_path, "sha256": object_map_hash, "bytes": object_map_bytes},
        "source": {"path": object_map["source"]["path"], "sha256": object_map["source"]["sha256"], "bytes": source["input_bytes"]},
        "trimap": {"path": trimap["relative_path"], "sha256": trimap["sha256"], "bytes": trimap["input_bytes"]},
    }
    if alpha_record:
        inputs_report["supplied_alpha"] = {"path": alpha_record["relative_path"], "sha256": alpha_record["sha256"], "bytes": alpha_record["input_bytes"]}
    for name, model in color_models.items():
        if model and model["kind"] == "aligned-image":
            record = model["record"]
            inputs_report[name] = {"path": record["relative_path"], "sha256": record["sha256"], "bytes": record["input_bytes"]}
    report = {
        "schema": REPORT_SCHEMA, "operation": "image.layer-extract.v1", "status": status,
        "delivery_state": "review-only-partial" if partial else "engineering-derived-not-accepted",
        "algorithm": {"id": method, "version": "1.1.0" if method == "local-trusted-projection" else "1.0.0",
                       "numeric_implementation": ("exact Fraction sample/bin arithmetic for encoded space; conservative IEEE-754 sRGB EOTF intervals for linear-sRGB; bounded fit-only native-bin witness and Q+R conditional empirical uncertainty after V2 rejection"
                                                   if method == "local-trusted-projection" else
                                                   "exact Fraction sample/bin arithmetic for encoded space; conservative IEEE-754 sRGB EOTF intervals for linear-sRGB")},
        "object": {"id": object_id, "semantic_role": object_declaration["semantic_role"], "authority": object_declaration["authority"], "authority_reference": object_declaration["authority_reference"]},
        "object_map_scope": {
            "consumed_and_validated": ["schema", "canvas", "source", "registration", "selected object id", "semantic_role", "authority", "authority_reference"],
            "structurally_read_but_not_evaluated": ["comparison", "protected_regions", "alpha_class", "occludes", "support_mask", "expected_components", "expected_holes", "expected_features", "opaque_union", "contamination_reference"],
            "statement": "Extraction does not audit object-map geometry, occlusion, protected regions, support masks, topology, ownership or contamination declarations."
        },
        "registration": {"kind": "identity-1-to-1", "dx": 0, "dy": 0, "canvas": {"width": width, "height": height}},
        "numeric_space": spec["numeric_space"], "space_authority": spec["space_authority"], "native_depth": depth,
        "method": method, "parameters": parameters, "inputs": inputs_report,
        "outputs": file_records,
        "counts": counts,
        "reason_counts": reason_counts,
        "reason_codes": REASONS,
        "provenance_codes": PROVENANCE,
        "applicability_encoding": {"file": "applicability.png", "rgb": "replicated bitfield", "bits": {"bit0": "in-scope", "bit1": "alpha-applicable", "bit2": "straight-color-applicable"}, "outside_scope": 0, "zero_alpha_color_not_applicable": 3, "both_channels_applicable": 7},
        "uncertainty_encoding": {"file": "uncertainty.png", "rgb": ["alpha-radius", "premultiplied-color-radius", "straight-color-radius"], "units": "ceil(normalized working-space radius * 1000); finite codes 0..253, 254 unknown, 255 finite saturation", "finite_max_code": 253, "saturation": 255, "unknown_or_unbounded": 254, "report_values_are_authoritative": True},
        "alpha_interval_encoding": {"file": "alpha-interval.png", "rgb": ["lower alpha code (exact for zero-radius supplied alpha; otherwise outward-rounded)", "stored alpha code", "upper alpha code (exact for zero-radius supplied alpha; otherwise outward-rounded)"], "depth": depth, "unknown": "ignore interval pixels where alpha provenance is zero"},
        "uncertainty_summary": {"maximum_alpha_radius": maximum_alpha_radius, "maximum_straight_color_radius": maximum_color_radius,
                                "maximum_premultiplied_radius": maximum_premultiplied_radius,
                                "conditional_bound": method != "local-trusted-projection", "local_empirical": local_diagnostics if method == "local-trusted-projection" else None},
        "resource_bounds": {"pixel_count": pixel_count, "unknown_pixels": unknown_count, "local_work_units": local_work,
                            "local_fit_witness_work_units": local_witness_work_budget[1],
                            "combined_local_work_units": local_work + local_witness_work_budget[1],
                            "maximum_combined_local_work_units": MAX_LOCAL_WORK,
                            "maximum_local_work_units": MAX_LOCAL_WORK, "aggregate_input_bytes": input_bytes, "maximum_aggregate_input_bytes": MAX_AGGREGATE_INPUT_BYTES,
                            "estimated_peak_buffer_bytes": estimated_peak, "maximum_estimated_peak_buffer_bytes": MAX_WORKING_BYTES,
                            "published_output_bytes": sum(len(data) for data in output_records.values()), "maximum_published_output_bytes": MAX_PUBLISHED_BYTES,
                            "maximum_seconds": MAX_OPERATION_SECONDS},
        "native_compile": "not-run", "owner_visual_acceptance": "not-evaluated",
        "limitations": ["Conditional numerical extraction does not establish original artistic truth", "Local model uncertainty is empirical, not a mathematical guarantee",
                        "Unknown pixels are transparent zero placeholders and are not recovered content", "No native Icon Composer rendering/compilation or owner visual acceptance was performed",
                        "Only identity-registered opaque standard sRGB PNG sources and the declared method subset are supported"],
        "runtime": {"python": os.sys.version.split()[0], "elapsed_seconds": round(time.monotonic() - started, 6)},
    }
    report_bytes = _json_bytes(report)
    if len(report_bytes) > MAX_REPORT_BYTES:
        _fail("limit-exceeded", "Extraction report exceeds its 8 MiB bound")
    output_records["report.json"] = report_bytes
    directory, published = _publish(root, request["directory"], output_records, deadline)
    return {"status": status, "operation": "image.layer-extract.v1", "directory": directory,
            "artifacts": published, "counts": counts, "elapsed_seconds": round(time.monotonic() - started, 6)}


def _write_alpha_interval(samples: bytearray, index: int, values: tuple[int, int, int], depth: int) -> None:
    _store_samples(samples, index, values, depth)


def _set_uncertainty(samples: bytearray, index: int, alpha: float | None, premultiplied: float | None,
                     straight: float | None) -> None:
    values = (_uncertainty_code(alpha), _uncertainty_code(premultiplied), _uncertainty_code(straight))
    samples[index * 3:index * 3 + 3] = bytes(values)


def _read_spec_bytes(root: Path, reference: object) -> tuple[str, bytes]:
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        _fail("invalid-extraction-spec", "inputs.spec must be a workspace path pinned by SHA-256")
    path_value, digest = reference["path"], reference["sha256"]
    if not isinstance(path_value, str) or not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        _fail("invalid-extraction-spec", "Spec reference must contain a relative path and lowercase SHA-256")
    path = checked_path(root, path_value)
    data = read_bounded(path, MAX_SPEC_BYTES)
    actual = sha256_bytes(data)
    if actual != digest:
        _fail("source-hash-mismatch", "Layer extraction spec SHA-256 does not match its pinned digest")
    return path_value, data


def _parse_json(data: bytes, label: str) -> dict:
    import json

    try:
        value = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError):
        _fail("invalid-extraction-spec", f"{label} is not valid UTF-8 JSON")
    if not isinstance(value, dict):
        _fail("invalid-extraction-spec", f"{label} root must be an object")
    return value
