"""Sanitized parameter mapping for the generated rotating finite-plate payload."""
from __future__ import annotations

from typing import Any


def model_parameters(config: dict[str, Any]) -> dict[str, Any]:
    """Return only public, parameterized geometry/setup fields from a validated config."""
    model = config["model"]
    return {
        "project_path": config["project_path"],
        "project_name": model["project_name"],
        "design_name": model["design_name"],
        "units": model["units"],
        "plate": dict(model["plate"]),
        "target": dict(config["target"]),
        "ground": dict(config["ground"]),
        "sbr": dict(config["sbr"]),
        "near_field": dict(config["near_field"]),
        "optimetrics": dict(config["optimetrics"]),
        "source_adapter": dict(model["source_adapter"]),
    }
