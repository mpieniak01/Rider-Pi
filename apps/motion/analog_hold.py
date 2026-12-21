"""Translate normalized panel inputs to Pi-owned direction presets."""

from __future__ import annotations

from math import copysign


def validate(command):
    """Check the same contract at the HTTP boundary and before resolving a BUS command."""
    if "analog" not in command or command.get("action") in ("stop", "estop", "disarm"):
        return
    panel = command.get("panel_id")
    if not (
        command.get("action") == "move"
        and command.get("mode") == "hold"
        and command.get("source") == "manual"
        and command.get("execution_context") == "panel"
        and command.get("device_settings") is True
        and isinstance(panel, str)
        and 0 < len(panel) <= 128
        and panel.strip()
    ):
        raise ValueError("analog_hold_panel_only")
    if any(key in command for key in ("intervene", "operator_intervention_version", "supersedes_operation_id")):
        raise ValueError("analog_hold_no_intervention")
    if any(key in command for key in ("vx", "yaw", "duration", "lx", "az", "w", "v", "speed", "dur", "t", "ms")):
        raise ValueError("device_settings_ambiguous_command")
    _validate_axes(command)


def _validate_axes(command):
    axes = command["analog"]
    if not isinstance(axes, dict) or set(axes) != {"vx", "yaw"}:
        raise ValueError("analog_hold_axes")
    if any(type(axis) not in (int, float) or not -1 <= axis <= 1 for axis in axes.values()):
        raise ValueError("analog_hold_range")
    vx, yaw = axes["vx"], axes["yaw"]
    if vx:
        direction = "forward" if vx > 0 else "backward"
        if "turn_mode" in command:
            raise ValueError("invalid_turn_mode")
    elif yaw:
        direction = "right" if yaw > 0 else "left"
        if command.get("turn_mode") != "in_place":
            raise ValueError("invalid_turn_mode")
    else:
        raise ValueError("analog_hold_use_release")
    if command.get("direction") != direction:
        raise ValueError("analog_hold_direction")


def _scaled(value, directions, positive, negative):
    if not value:
        return 0.0
    preset = directions[positive if value > 0 else negative]
    if not preset["speed"]:
        raise ValueError("analog_hold_direction_disabled")
    return copysign(max(preset["minimum"], abs(value) * preset["speed"]), value)


def resolve(controls, axes):
    """Never use a client-supplied actuator speed, ramp or duration."""
    directions = controls["directions"]
    return {
        "vx": _scaled(axes["vx"], directions, "forward", "backward"),
        "yaw": _scaled(axes["yaw"], directions, "right", "left"),
    }
