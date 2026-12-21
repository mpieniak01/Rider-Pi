"""Pi manual analog contract. Temporary settings, fake clock and in-memory adapter only."""

import time

import pytest
from motion_fakes import executor as executor
from test_held_motion import advance, intent
from test_manual_settings import operator_arm
from test_panel_authority import arm_panel

from apps.motion import manual_settings as settings
from common.motion_commands import normalize_control
from services.safety_contract import command_envelope


def sample(instance, direction="forward", vx=0.5, yaw=0.25):
    """Build the same envelope as the manual panel, with no raw actuator values."""
    return intent(
        instance,
        direction=direction,
        panel_id="xr",
        analog={"vx": vx, "yaw": yaw},
        **({"turn_mode": "in_place"} if not vx else {}),
    )


@pytest.mark.parametrize(
    "direction,vx,yaw",
    [
        ("forward", 0.6, 0),
        ("forward", 0.6, 0.5),
        ("forward", 0.6, -0.5),
        ("backward", -0.5, 0),
        ("backward", -0.5, 0.75),
        ("backward", -0.5, -0.75),
        ("left", 0, -0.6),
        ("right", 0, 0.6),
    ],
)
def test_normalized_hold_to_fake_adapter_with_device_speeds(executor, monkeypatch, direction, vx, yaw):
    instance, clock = executor
    monkeypatch.setattr(time, "time", clock)
    assert settings.snapshot()["control_modes"]["analog_hold_version"] == 1
    speeds = {"forward": 0.3, "backward": 0.15, "left": 0.2, "right": 0.25}
    settings.update({}, settings.read()["revision"], directions={k: {"speed": v} for k, v in speeds.items()})
    arm_panel(instance, "xr")
    for _ in range(5):
        row = command_envelope(normalize_control(sample(instance, direction, vx, yaw)))
        ack = instance.apply(row)
        assert ack["status"] == "accepted"
        assert ack["physical_completion"] == "unverified"
        advance(instance, clock, 0.14)
    assert instance.adapter.calls[-1][0] == "move"
    assert instance.adapter.calls[-1][1:] == pytest.approx(
        (vx * speeds[direction], yaw * speeds["right" if yaw > 0 else "left"])
    )
    release = intent(instance, "release", direction, panel_id="xr", **({"turn_mode": "in_place"} if not vx else {}))
    assert instance.apply(release)["accepted"]
    advance(instance, clock, 0.52)
    assert instance.controller.stopped
    assert instance.gate.state == "ARMED"


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "pulse"},
        {"mode": "release"},
        {"action": "turn"},
        {"intervene": True},
        {"turn_mode": "in_place"},
        {"source": "navigation"},
        {"panel_id": None},
        {"execution_context": "agent"},
        {"device_settings": False},
        {"direction": "backward"},
        {"vx": 0.1},
        {"analog": None},
        {"analog": {"vx": 1}},
        {"analog": {"vx": 0, "yaw": 0}},
        {"analog": {"vx": 0, "yaw": 1}, "direction": "right"},
        {"analog": {"vx": True, "yaw": 0}},
        {"analog": {"vx": "1", "yaw": 0}},
        {"analog": {"vx": 1.01, "yaw": 0}},
        {"analog": {"vx": 1, "yaw": -1.01}},
        {"analog": {"vx": 1, "yaw": float("nan")}},
        {"analog": {"vx": float("inf"), "yaw": 0}},
        {"analog": {"vx": 1, "yaw": 0, "duration": 8}},
    ],
)
def test_invalid_input_rejected_by_http_and_executor(executor, monkeypatch, change):
    instance, clock = executor
    monkeypatch.setattr(time, "time", clock)
    arm_panel(instance, "xr")
    row = {**sample(instance), **change}
    with pytest.raises(ValueError):
        command_envelope(row)
    assert instance.apply(row)["status"] == "rejected"
    assert instance.controller.stopped


def test_unbound_manual_arm_cannot_accept_analog(executor):
    instance, _ = executor
    operator_arm(instance)
    assert instance.apply(sample(instance))["reason"] == "analog_hold_requires_panel_arm"


def test_analog_stale_foreign_and_lost_renewals(executor):
    instance, clock = executor
    arm_panel(instance, "xr")
    assert instance.apply(sample(instance))["accepted"]
    advance(instance, clock, 0.1)
    assert not instance.controller.stopped
    deadline = instance.controller.deadline
    for change in ({"panel_id": "other"}, {"settings_revision": -1}, {"generation": "other"}, {"ts": clock() - 1}):
        assert instance.apply({**sample(instance), **change})["status"] == "rejected"
        assert instance.controller.deadline <= deadline
    advance(instance, clock, 0.42)
    assert instance.controller.stopped
    assert instance.controller.o_lx == instance.controller.o_az == 0


def test_analog_disabled_axis_rejects_entire_curve_and_minimum_applies_only_to_nonzero(executor):
    instance, _ = executor
    settings.update(
        {},
        settings.read()["revision"],
        directions={"forward": {"minimum": 0.05, "speed": 0.1}, "right": {"speed": 0}},
    )
    arm_panel(instance, "xr")
    assert instance.apply(sample(instance))["reason"] == "analog_hold_direction_disabled"
    assert instance.controller.stopped
    assert instance.apply(sample(instance, vx=0.1, yaw=0))["accepted"]
    assert instance.controller.t_lx == 0.05
    assert instance.controller.t_az == 0


@pytest.mark.parametrize("action", ["stop", "estop", "disarm"])
def test_stop_ignores_invalid_analog_metadata(executor, action):
    instance, clock = executor
    arm_panel(instance, "xr")
    assert instance.apply(sample(instance))["accepted"]
    advance(instance, clock, 0.1)
    assert not instance.controller.stopped
    assert instance.apply(command_envelope({"action": action, "analog": "bad"}))["accepted"]
    assert instance.controller.stopped
    assert instance.gate.state != "ARMED"


def test_curve_reversal_crosses_zero_and_no_renewal_stops_both_axes(executor):
    instance, clock = executor
    arm_panel(instance, "xr")
    assert instance.apply(sample(instance))["accepted"]
    advance(instance, clock, 0.16)
    assert instance.controller.o_lx > 0 and instance.controller.o_az > 0
    assert instance.apply(sample(instance, "backward", -0.5, -0.25))["accepted"]
    outputs = []
    for _ in range(16):
        advance(instance, clock, 0.02)
        outputs.append((instance.controller.o_lx, instance.controller.o_az))
    assert (0, 0) in outputs
    assert outputs[-1][0] < 0 and outputs[-1][1] < 0
    advance(instance, clock, 0.2)
    assert instance.controller.o_lx == instance.controller.o_az == 0
    assert instance.controller.stopped
    assert instance.gate.state == "ARMED"
