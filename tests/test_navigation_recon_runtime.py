"""Recon uses the real Pi lease with a motion log, no hardware or network."""

import pytest
from test_axis_guidance import guided, reply

from apps.compute.decision_lease import DecisionLease
from apps.compute.journey import JourneyProgress


class ReconWorld:
    def __init__(self):
        self.now, self.sequence = 10.0, 0
        self.outputs = []
        self.config = guided("steer")
        self.config.update(max_motion_ms=150, decision_budget_ms=300)
        self.lease = DecisionLease(
            self.config,
            "offline",
            lambda *args: self.outputs.append(("go", *args)),
            lambda: self.outputs.append(("halt",)),
            lambda: self.now,
            pause=lambda *args: self.outputs.append(("zero", *args)),
            steer=lambda *args: self.outputs.append(("steer", *args)),
            feedback_wait=True,
        )
        self.lease.journey = JourneyProgress(
            {"version": 1, "id": "recon-test", "maneuver_epoch": 0},
            lambda: self.now,
            recon={"version": 1, "duration_s": 15},
        )

    def frame(self, action="go", *, changes=None, clear_count=0, blocked=None):
        self.sequence += 1
        identity, recon, _ = self.lease.frame_context(self.now)
        row = reply(self.config, action, self.sequence)
        row.update(
            state="clear",
            raw_state="clear",
            journey=identity,
            recon=recon,
            host_session="offline-host",
            motion_reason="recon_scanning" if action == "stop" else "fresh_clear_path",
            maneuver_clear_count=clear_count,
        )
        for path in row["paths"].values():
            path["farther_outlier_pixels"] = 0
        if blocked:
            row["paths"][blocked]["state"] = "obstacle"
        row.update(changes or {})
        accepted = self.lease.accept(row, row["frame_id"], self.sequence, self.now)
        self.now += 0.07
        return accepted

    def approach_scan(self):
        for _ in range(4):
            assert self.frame()
        recon = self.lease.recon
        assert recon.phase == "scan"
        while recon.settling(self.now):
            self.frame("stop")
        return recon.side

    def steer(self, side, **changes):
        return self.frame("steer_" + side, clear_count=3, changes={"motion_reason": "recon_heading_clear", **changes})


def test_recon_turn_requires_two_local_scoped_zero_samples_and_new_capture():
    w = ReconWorld()
    side = w.approach_scan()
    w.frame("stop", clear_count=1)
    w.frame("stop", clear_count=2)
    assert w.steer(side)
    assert w.outputs[-1][:2] == ("steer", side)
    assert w.lease.journey.context["maneuver_epoch"] == 0
    assert w.lease.turn_count == 0
    report = w.lease.journey.snapshot()["recon"]
    assert report["turns"] == 1 and report["phase"] == "settling" and report["side"] is None
    while w.lease.recon.settling(w.now):
        w.frame("stop")
    assert w.approach_scan() != side


@pytest.mark.parametrize("error", ["premature", "opposite", "no_coverage", "recess", "old_scan"])
def test_unqualified_recon_arc_never_reaches_motion(error):
    w = ReconWorld()
    side = w.approach_scan()
    if error != "premature":
        w.frame("stop", clear_count=1)
        w.frame("stop", clear_count=2)
    if error == "opposite":
        side = "right" if side == "left" else "left"
    changes = {}
    if error == "no_coverage":
        changes["paths"] = {}
    if error == "recess":
        changes["farther_outlier_pixels"] = 1
    if error == "old_scan":
        changes["recon"] = {**w.lease.recon.request(), "scan_id": 0}
    assert not w.steer(side, **changes)
    assert w.lease.latched
    assert not any(row[0] == "steer" for row in w.outputs)


def test_blocked_arc_checks_other_side_and_then_can_continue_straight():
    w = ReconWorld()
    first = w.approach_scan()
    scan_id = w.lease.recon.scan_id
    for _ in range(5):
        w.frame("stop", blocked=first)
    second = w.lease.recon.side
    assert second != first and w.lease.recon.scan_id > scan_id
    for _ in range(5):
        w.frame("stop", blocked=second)
    assert w.lease.recon.side is None
    assert w.frame()


@pytest.mark.parametrize("reason", ["avoidance_no_clear_maneuver", "avoidance_near_guard", "avoidance_recess"])
def test_dead_end_with_no_qualified_avoidance_stops(reason):
    w = ReconWorld()
    assert w.frame()
    for _ in range(5):
        w.frame(
            "stop",
            changes={
                "state": "obstacle",
                "raw_state": "obstacle",
                "motion_reason": reason,
            },
        )
    assert w.lease.journey.snapshot()["reason"] == "recon_no_safe_exit"
    assert w.outputs[-1] == ("halt",)


def test_unknown_views_exhaust_both_scan_sides_without_declaring_blockage():
    w = ReconWorld()
    w.approach_scan()
    index = len(w.outputs)
    unknown = {
        "state": "unknown",
        "raw_state": "unknown",
        "reason": "temporal_uncertainty",
        "motion_reason": "temporal_uncertainty",
        "paths": {},
    }
    for _ in range(10):
        assert not w.frame("stop", changes=unknown)
    assert w.lease.journey.snapshot()["state"] == "waiting"
    assert w.lease.recon.side is None
    assert [row[0] for row in w.outputs[index:]] == ["zero"] * 10
    assert w.frame()


@pytest.mark.parametrize("action", ["go", "stop"])
def test_clear_observation_with_short_permit_breaks_blockage_streak(action):
    w = ReconWorld()
    obstacle = {
        "state": "obstacle",
        "raw_state": "obstacle",
        "motion_reason": "avoidance_near_guard",
    }
    for _ in range(2):
        w.frame("stop", changes=obstacle)
    assert not w.frame(action, changes={"valid_for_ms": 40})
    assert w.outputs[-1][0] == "zero"
    for _ in range(4):
        w.frame("stop", changes=obstacle)
        assert not w.lease.latched
    w.frame("stop", changes=obstacle)
    assert w.lease.journey.snapshot()["reason"] == "recon_no_safe_exit"
    assert w.outputs[-1] == ("halt",)


def test_incomplete_blockage_streak_does_not_end_recon():
    from apps.compute.recon import ReconProgress

    recon = ReconProgress({"version": 1, "duration_s": 15}, lambda: 10, 0)
    decision = {"action": "stop", "state": "obstacle", "motion_reason": "avoidance_near_guard"}
    for at in (10.01, 10.02, 10.03, 10.04, 10.60, 10.61, 10.62, 10.63):
        assert recon.paused({}, decision, at) is None
    assert recon.paused({}, decision, 10.64) == "recon_no_safe_exit"


def test_revisiting_recognized_view_prefers_its_untried_side():
    w = ReconWorld()
    place_a = {"version": 1, "id": 1}
    place_b = {"version": 1, "id": 2}
    for expected, place in (("left", place_a), ("right", place_b)):
        assert w.approach_scan() == expected
        w.frame("stop", clear_count=1)
        w.frame("stop", clear_count=2, changes={"recon_place": place})
        assert w.steer(expected, recon_place=place)
        while w.lease.recon.settling(w.now):
            w.frame("stop")

    assert w.approach_scan() == "left"
    scan_id = w.lease.recon.scan_id
    w.frame("stop", clear_count=1)
    w.frame("stop", clear_count=2, changes={"recon_place": place_a})
    assert w.lease.recon.side == "right"
    assert w.lease.recon.scan_id == scan_id + 1
    assert w.lease.journey.snapshot()["recon"]["revisits"] == 1
    assert w.lease.journey.snapshot()["recon"]["places"] == 2
    w.frame("stop", clear_count=1, changes={"recon_place": place_a})
    w.frame("stop", clear_count=2, changes={"recon_place": place_a})
    assert w.steer("right", recon_place=place_a)
    assert w.outputs[-1][:2] == ("steer", "right")


def test_place_id_with_bad_type_cannot_change_existing_selection():
    w = ReconWorld()
    assert w.approach_scan() == "left"
    w.frame("stop", clear_count=1)
    w.frame("stop", clear_count=2, changes={"recon_place": {"version": True, "id": 1}})
    assert w.steer("left", recon_place={"version": 1, "id": 1})
    assert w.lease.journey.snapshot()["recon"]["places"] == 0


def test_recon_status_and_remaining_time_include_preparation_after_arm():
    w = ReconWorld()
    journey = JourneyProgress(
        w.lease.journey.context,
        lambda: w.now,
        recon={"version": 1, "duration_s": 15},
        elapsed_s=2.5,
    )
    assert journey.snapshot()["elapsed_s"] == 2.5
    assert journey.recon.deadline - w.now == 12.5


def test_recon_time_limit_cannot_be_extended_by_fresh_frames():
    w = ReconWorld()
    w.now = w.lease.recon.deadline
    assert not w.lease.tick()
    assert not w.frame()
    assert w.outputs == [("halt",)]
    assert w.lease.journey.snapshot()["state"] == "completed"
