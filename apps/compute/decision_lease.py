"""Bounded motor permits; fresh replies never revive a terminally stopped run."""

from __future__ import annotations

import math
import threading
import time

from apps.compute.journey import JourneyProgress
from apps.motion.limits import MAX_DECISION_MS


class DecisionLease:
    def __init__(
        self,
        config,
        run_id,
        drive,
        stop,
        clock=time.monotonic,
        *,
        pause=None,
        feedback_wait=False,
        turn=None,
        steer=None,
        journey=None,
    ):
        self.config = dict(config)
        self.run_id = run_id
        self.drive, self.stop, self.clock = drive, stop, clock
        self.turn = turn
        self.steer = steer
        self.turn_count = 0
        self.journey = JourneyProgress(journey, clock) if journey is not None else None
        self.paused_for_obstacle = False
        self.correction_after = None
        self.pause = pause
        self.feedback_wait = feedback_wait and pause is not None
        self.feedback_deadline = None
        self.lock = threading.Lock()
        self.last_seq = -1
        self.deadline = None
        self.latched = False
        self.moving = False
        self.reason = "waiting_for_decision"

    def halt(self, reason):
        with self.lock:
            self._halt(reason)

    def _halt(self, reason):
        if self.latched:
            self.stop()
            return
        self.latched = True
        if self.journey is not None:
            self.journey.end(reason)
        self.reason = reason
        self.deadline = None
        self.feedback_deadline = None
        self.moving = False
        self.stop()

    def _wait_for_feedback(self, now):
        if not self.feedback_wait or self.feedback_deadline is None or now >= self.feedback_deadline:
            return False
        # The executor already zeros the bounded command at its deadline/pulse
        # end. Clearing this permit never emits or renews a motion command.
        self.deadline = None
        self.moving = False
        self.reason = "awaiting_fresh_decision"
        if self.journey is not None:
            self.journey.waiting(self.reason, reset_clear=False)
        return True

    def await_fresh_capture(self):
        with self.lock:
            return self._await_fresh_capture(self.clock())

    def _await_fresh_capture(self, now):
        if (
            self.latched
            or self.journey is None
            or not self.journey.active
            or not self.feedback_wait
            or self.feedback_deadline is None
            or now >= self.feedback_deadline
            or self.deadline is not None
            and now < self.deadline
        ):
            return False
        # The previous bounded motor output has already expired. Drop this
        # capture without renewing any deadline or submitting another command.
        return self._wait_for_feedback(now)

    def _defer_short_permit(self, now):
        if not self.feedback_wait:
            self._halt("decision_budget_exhausted")
            return False
        # A validated, still-fresh reply proves live feedback but cannot grant
        # a useful motor pulse. Submit ZERO, never stretch its old GO permit.
        # This zero-only window uses the existing feedback budget and original
        # executor ARM; it cannot rearm or revive an expired generation.
        duration = min(self.config["max_motion_ms"] / 1000, 0.15)
        self.feedback_deadline = now + self.config["decision_budget_ms"] / 1000
        self.deadline = now + duration
        self.moving = False
        self.reason = "awaiting_fresh_decision"
        if self.journey is not None:
            self.journey.waiting(self.reason, reset_clear=False)
        try:
            self.pause(duration)
        except Exception:
            self._halt("motion_submission_failed")
            raise
        return False

    @property
    def recon(self):
        return self.journey.recon if self.journey is not None else None

    def frame_context(self, captured):
        with self.lock:
            journey = dict(self.journey.context) if self.journey is not None else None
            if self.recon is None:
                return journey, None, False
            return journey, self.recon.request(), self.recon.settling(captured)

    def _time_limit_reached(self, now):
        if self.recon is not None and not self.latched and now >= self.recon.deadline:
            self._halt("recon_time_limit")
            return True
        return False

    def tick(self):
        with self.lock:
            now = self.clock()
            if self._time_limit_reached(now):
                return False
            if (self.feedback_deadline is not None and now >= self.feedback_deadline) or (
                self.deadline is not None and now >= self.deadline and not self._wait_for_feedback(now)
            ):
                self._halt("decision_timeout")
            return not self.latched

    def accept(self, decision, frame_id, sequence, captured_monotonic):
        with self.lock:
            if self.latched:
                return False
            now = self.clock()
            if self._time_limit_reached(now):
                return False
            if self.feedback_deadline is not None and now >= self.feedback_deadline:
                self._halt("decision_timeout")
                return False
            if self.deadline is not None and now >= self.deadline and not self._wait_for_feedback(now):
                self._halt("decision_timeout")
                return False
            admitted = self._admit_decision(decision, frame_id, sequence, captured_monotonic, now)
            if admitted is None:
                return False
            identity, remaining = admitted
            if self.recon is not None:
                self.recon.observe(decision, captured_monotonic)
            valid = decision["valid_for_ms"]
            self.last_seq = sequence
            self.reason = str(decision.get("reason", "unknown"))[:128]
            if decision["action"] in {"turn_left", "turn_right", "steer_left", "steer_right"}:
                return self._accept_turn(decision, now, remaining, captured_monotonic)
            if decision["action"] == "stop":
                return self._accept_stop(decision, identity, now, remaining, valid, captured_monotonic)
            return self._accept_go(decision, now, remaining, valid, captured_monotonic)

    def _accept_go(self, decision, now, remaining, valid, captured):
        if self.recon is not None and (self.recon.side is not None or self.recon.settling(captured)):
            self._halt("navigation_recon_action_invalid")
            return False
        if (
            (decision.get("state") != "clear" and decision.get("action") != "slow")
            or type(decision.get("clear_count")) is not int
            or decision["clear_count"] < 3
            or self.config["mode"] != "drive"
            or self.config["verified"] is not True
            or decision.get("model_sha256") != self.config["model_sha256"]
        ):
            self._halt("decision_not_authorized")
            return False
        permit = min(remaining, valid / 1000)
        duration = min(permit, self.config["max_motion_ms"] / 1000)
        if duration < 0.05:
            return self._defer_short_permit(now)
        # Pulse length is enforced by the executor. The lease tracks freshness,
        # so a fresh reply after a completed pulse can renew the same run.
        if self.feedback_wait:
            self.feedback_deadline = now + self.config["decision_budget_ms"] / 1000
        self.deadline = now + permit
        self.moving = True
        self.paused_for_obstacle = False
        try:
            factor = decision["temporal"]["speed_factor"] if decision["action"] == "slow" else 1.0
            self.drive(self.config["speed"] * factor, duration)
        except Exception:
            self._halt("motion_submission_failed")
            raise
        if self.journey is not None:
            recovering = self.journey.after_correction is not None
            if self.journey.clear(captured):
                self.turn_count = 0
            if self.recon is not None and decision["action"] == "go":
                self.recon.advanced(self.deadline, obstacle_recovery=recovering)
        return True

    def _admit_decision(self, decision, frame_id, sequence, captured_monotonic, now):
        if not self._admit_model_reply(decision):
            return None
        identity = {
            "protocol_version": self.config.get("avoidance", {}).get("protocol_version", 2)
            if self.config.get("avoidance", {}).get("enabled")
            else 1,
            "run_id": self.run_id,
            "frame_id": frame_id,
            "sequence": sequence,
            "config_revision": self.config["revision"],
        }
        remaining = self.config["decision_budget_ms"] / 1000 - (now - captured_monotonic)
        if not self._reply_identity_matches(decision, identity, sequence, captured_monotonic, now):
            self._halt("decision_invalid_or_expired")
            return None
        if (self.journey is None and ("journey" in decision or "recon" in decision)) or (
            self.journey is not None and not self.journey.validate_reply(decision)
        ):
            self._halt("navigation_journey_identity_mismatch")
            return None
        valid = decision.get("valid_for_ms")
        if type(valid) is not int or not 0 < valid <= MAX_DECISION_MS:
            self._halt("decision_invalid_or_expired")
            return None
        actions = self._allowed_actions(identity["protocol_version"])
        if decision.get("action") not in actions:
            self._halt("decision_invalid_action")
            return None
        if not self._admit_maneuver_evidence(decision, identity["protocol_version"], captured_monotonic):
            return None
        if remaining <= 0:
            # A correctly bound late GO is never actuated. A continuous journey
            # may await a NEW capture inside its existing feedback window only.
            if self._await_late_go(decision, now):
                return None
            self._halt("decision_invalid_or_expired")
            return None
        if self.recon is not None:
            remaining = min(remaining, self.recon.deadline - now)
        return identity, remaining

    def _admit_maneuver_evidence(self, decision, protocol_version, captured_monotonic):
        """Reject invalid or stale collision and ground evidence in order."""
        from services.collision_geometry import evidence_valid

        if decision["action"] != "stop" and not evidence_valid(self.config, decision):
            self._halt("navigation_collision_evidence_invalid")
            return False
        if (
            decision["action"] != "stop"
            and self.correction_after is not None
            and captured_monotonic <= self.correction_after
        ):
            self._halt("avoidance_capture_pending")
            return False
        if (
            protocol_version == 3
            and self.config["avoidance"].get("geometry", {}).get("mode") == "ground"
            and decision["action"] != "stop"
            and not self._ground_evidence(decision)
        ):
            self._halt("navigation_ground_evidence_invalid")
            return False
        return True

    def _reply_identity_matches(self, decision, identity, sequence, captured_monotonic, now):
        return not (
            not isinstance(decision, dict)
            or any(decision.get(k) != v for k, v in identity.items())
            or any(type(decision.get(k)) is not int for k in ("protocol_version", "sequence", "config_revision"))
            or not math.isfinite(captured_monotonic)
            or now < captured_monotonic
            or type(sequence) is not int
            or sequence <= self.last_seq
        )

    def _admit_model_reply(self, decision):
        from services.navigation_behavior import reply_valid
        from services.perception_selection import drive_supported

        if not isinstance(decision, dict) or not reply_valid(self.config, decision):
            self._halt("navigation_behavior_identity_mismatch")
            return False
        perception = self.config.get("perception", {})
        if not drive_supported(perception):
            self._halt("navigation_model_observe_only")
            return False
        if perception.get("model_id") and (
            decision.get("model_id") != perception["model_id"]
            or decision.get("artifact_sha256") != perception.get("artifact_sha256")
        ):
            self._halt("navigation_model_identity_mismatch")
            return False
        return True

    def _allowed_actions(self, protocol_version):
        from services.navigation_behavior import active

        actions = {"go", "stop"}
        if active(self.config):
            actions.add("slow")
        if protocol_version == 2:
            actions |= {"turn_left", "turn_right"}
        if protocol_version == 3:
            actions |= {"steer_left", "steer_right"}
            from services.axis_guidance import allows_turn

            if allows_turn(self.config):
                actions |= {"turn_left", "turn_right"}
        return actions

    def _await_late_go(self, decision, now):
        return (
            decision["action"] == "go"
            and decision.get("state") == "clear"
            and type(decision.get("clear_count")) is int
            and decision["clear_count"] >= 3
            and self.config["mode"] == "drive"
            and self.config["verified"] is True
            and decision.get("model_sha256") == self.config["model_sha256"]
            and self._await_fresh_capture(now)
        )

    def _accept_stop(self, decision, identity, now, remaining, valid, captured):
        if identity["protocol_version"] == 3 and decision.get("terminal_stop") is True:
            self._halt(str(decision.get("motion_reason", "avoidance_no_progress")))
            return False
        if self.pause is None:
            # Older callers without scoped zero output retain terminal STOP.
            if self.moving or decision.get("state") != "clear":
                self._halt(self.reason)
            return False
        if decision.get("state") not in {"clear", "obstacle", "unknown"}:
            self._halt("decision_invalid_state")
            return False
        if decision.get("state") == "unknown" and self.reason not in {
            "vision_image_quality",
            "vision_low_confidence",
            "vision_floor_uncertainty",
            "depth_ground_orientation",
            "ground_reference_uncertain",
            "geometry_calibration_missing",
            "ground_projection_incomplete",
            "temporal_evidence_unavailable",
            "temporal_tracking_lost",
            "temporal_history_pending",
            "temporal_uncertainty",
            "temporal_gap",
            "temporal_source_changed",
            "temporal_releasing",
            "navigation_context_changed",
            "navigation_duplicate_frame",
            "navigation_time_discontinuity",
            "navigation_frame_gap",
            "navigation_invalid_evidence",
            "navigation_tracking_lost",
            "navigation_clear_confirmation",
            "navigation_obstacle_confirmation",
            "navigation_local_uncertainty",
        }:
            self._halt(self.reason)
            return False
        permit = min(remaining, valid / 1000)
        duration = min(permit, self.config["max_motion_ms"] / 1000)
        if duration < 0.05:
            return self._defer_short_permit(now)
        # A fresh visual STOP renews only a zero goal in the original ARM.
        # The watchdog also expires paused runs; old GO cannot revive them.
        if self.feedback_wait:
            self.feedback_deadline = now + self.config["decision_budget_ms"] / 1000
        self.deadline = now + permit
        self.moving = False
        self.reason = str(decision.get("motion_reason", self.reason))[:128]
        if self.journey is not None:
            self.journey.waiting(self.reason)
        try:
            self.pause(duration)
            self.paused_for_obstacle = decision.get("state") == "obstacle"
        except Exception:
            self._halt("motion_submission_failed")
            raise
        if self.recon is not None and (reason := self.recon.paused(self.config, decision, captured)):
            self._halt(reason)
        return False

    @staticmethod
    def _turn_paths_clear(decision, side):
        paths = decision.get("paths")
        path = paths.get(side) if isinstance(paths, dict) else None
        guard = paths.get("guard") if isinstance(paths, dict) else None
        if any(
            not isinstance(row, dict) or row.get("state") != "clear" or row.get("coverage_complete") is not True
            for row in (path, guard)
        ):
            return False
        return True

    def _accept_turn(self, decision, now, remaining, captured):
        surveying = decision.get("motion_reason") == "recon_heading_clear"
        if surveying and (self.recon is None or not self.recon.may_steer(self.config, decision, captured)):
            self._halt("navigation_recon_action_invalid")
            return False
        settings = self.config["avoidance"]
        curved = decision["action"].startswith("steer_")
        callback = self.steer if curved else self.turn
        side = decision["action"].split("_", 1)[1]
        from services.collision_geometry import selection

        collision = selection(self.config) is not None
        sectors = decision.get("sectors")
        sector = sectors.get(side) if isinstance(sectors, dict) else None
        if not collision and not isinstance(sector, dict):
            self._halt("avoidance_invalid_sector")
            return False
        if not self._turn_authorized(decision, settings, callback, curved, collision, sector, side, surveying):
            self._halt("avoidance_not_authorized")
            return False
        if curved and not self._turn_paths_clear(decision, side):
            self._halt("avoidance_path_not_clear")
            return False
        permit = min(remaining, decision["valid_for_ms"] / 1000)
        duration = min(permit, self.config["max_motion_ms"] / 1000, settings["turn_ms"] / 1000)
        if duration < 0.05:
            return self._defer_short_permit(now)
        if self.feedback_wait:
            self.feedback_deadline = now + self.config["decision_budget_ms"] / 1000
        self.deadline = now + permit
        self.moving = True
        if not surveying:
            self.turn_count += 1
        self.paused_for_obstacle = False
        try:
            callback(side, duration)
            from services.axis_guidance import selection as guidance

            if guidance(self.config) is not None:
                self.correction_after = self.deadline + 0.1
            if self.recon is not None:
                self.recon.corrected(self.deadline, survey_turn=surveying, decision=decision)
            if self.journey is not None:
                if surveying:
                    self.journey.state, self.journey.reason = decision["action"], "recon_heading_clear"
                else:
                    self.journey.corrected(decision["action"], self.deadline)
        except Exception:
            self._halt("motion_submission_failed")
            raise
        return True

    def _turn_authorized(self, decision, settings, callback, curved, collision, sector, side, surveying):
        """Keep every original maneuver permission check in the same order."""
        from services.collision_geometry import path_valid

        return not (
            callback is None
            or not settings["sweep_verified"]
            or (not curved and not self.paused_for_obstacle)
            or self.config["mode"] != "drive"
            or not self.config["verified"]
            or decision.get("model_sha256") != self.config["model_sha256"]
            or decision.get("state") != ("clear" if surveying else "obstacle")
            or decision.get("farther_outlier_pixels", 0) != 0
            or (collision and not path_valid(decision, side if curved else "rotation"))
            or (not collision and (sector.get("state") != "clear" or sector.get("coverage_complete") is not True))
            or type(decision.get("maneuver_clear_count")) is not int
            or decision["maneuver_clear_count"] < 3
            or self.turn_count >= settings["max_turn_pulses"]
        )

    def _ground_evidence(self, decision):
        geometry = self.config["avoidance"].get("geometry", {})
        if any(
            type(geometry.get(key)) not in (int, float) or not math.isfinite(geometry[key]) or geometry[key] <= 0
            for key in ("fx", "fy", "radius_ratio")
        ):
            return False
        reference = decision.get("ground_reference")
        if not isinstance(reference, dict) or decision.get("geometry") != "ground_capsule":
            return False
        normal = reference.get("normal")
        height = reference.get("height")
        support = decision.get("ground_support")
        return (
            isinstance(normal, list)
            and len(normal) == 3
            and all(type(x) in (int, float) and math.isfinite(x) for x in normal)
            and normal[1] >= 0.2
            and 0.9 <= sum(x * x for x in normal) <= 1.1
            and type(height) in (int, float)
            and math.isfinite(height)
            and height > 0
            and type(support) in (int, float)
            and math.isfinite(support)
            and 0.3 <= support <= 1
        )
