"""Retained ForecastOutput variants for reader-negative fixtures.

A ForecastOutput refuses turning-point outputs bound to another output version,
so ``dataclasses.replace`` alone cannot model a retained record whose engine,
model, dataset, identity or origin was changed in storage. ``rebound_output``
applies the change and rebinds both turning-point outputs to the changed
version, so a fixture exercises only the fault it names.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from modules.forecastops.domain.forecasting import ForecastOutput


def rebound_output(output: ForecastOutput, **changes: Any) -> ForecastOutput:
    probe = ForecastOutput.__new__(ForecastOutput)
    probe.__dict__.update({**output.__dict__, **changes})
    binding = probe.output_binding
    return replace(
        output,
        **changes,
        turning_point_index=replace(output.turning_point_index, binding=binding),
        turning_point_calibrated_probability=replace(
            output.turning_point_calibrated_probability, binding=binding
        ),
    )
