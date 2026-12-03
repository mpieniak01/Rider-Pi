"""Warm perception session layered on the existing single navigation runner."""

from __future__ import annotations

import math
import threading
import time
import uuid

from apps.compute.client import ComputeError
from apps.compute.decision_lease import DecisionLease
from apps.compute.journey import JourneyProgress
from apps.compute.qualification import Qualification
from apps.safety.intent import write_intent_status


class OperatorLifecycle:
    def __init__(self, runner):
        # Lease callbacks can enter sync while holding DecisionLease.lock.
        # Lifecycle code must never acquire a lease lock under this mutex.
        self.lock = threading.RLock()
        self.runner = runner
        self.enabled = False
        self.journey_id = None
        self.panel_id = None
        self.claim = None
        self.operation = None
        self.pause_reason = None
        self.qualification = None
        self.authorized = False
        self.qualified = False
        self.last_claim = float("-inf")
        self.last_journey = None

    def _qualification(self):
        runner = self.runner
        ground = (
            runner.policy.get("avoidance", {}).get("enabled")
            and runner.policy["avoidance"].get("protocol_version") == 3
            and runner.policy["avoidance"].get("geometry", {}).get("mode") == "ground"
        )
        return Qualification(
            runner.policy,
            runner.run_id,
            runner.clock(),
            validate_evidence=runner.lease._ground_evidence if ground else None,
        )

    def admit(self, safety, intent):
        with self.lock:
            return self._admit(safety, intent)

    def _admit(self, safety, intent):
        control = safety.get("operator_control") or {}
        panel = (safety.get("panel_control") or {}).get("holder")
        if control.get("version") == 1 and control.get("state") in {"qualifying", "active"} and panel and intent:
            self.enabled = True
            self.panel_id = panel
            self.claim = dict(intent)
            self.operation = control.get("operation_id")
            self.qualification = self._qualification()
            self.authorized = True
            if safety.get("arming_mode") == "journey":
                journey = safety.get("journey") or {}
                if (
                    type(safety.get("navigation_journey_version")) is not int
                    or safety["navigation_journey_version"] != 1
                    or journey.get("active") is not True
                ):
                    raise ComputeError("navigation_journey_update_required")
                identity = {"version": 1, "id": journey.get("id"), "maneuver_epoch": 0}
                options = journey.get("recon")
                elapsed = 0.0
                if options is not None:
                    if (
                        type(safety.get("navigation_recon_version")) is not int
                        or safety["navigation_recon_version"] != 1
                    ):
                        raise ComputeError("navigation_recon_update_required")
                    samples = (journey.get("elapsed_s", 0), safety.get("age_s", 0))
                    if any(
                        type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in samples
                    ):
                        raise ComputeError("navigation_recon_invalid")
                    elapsed = sum(samples)
                self.runner.lease.journey = JourneyProgress(
                    identity, self.runner.clock, recon=options, elapsed_s=elapsed
                )
                self.journey_id = identity["id"]
            epoch = self.runner.run_id
            generation = safety.get("generation")
            self.runner.lease.stop = lambda: self.runner.stop(expected_run_id=epoch, expected_generation=generation)
            self.runner.lease.drive = lambda *args, **kwargs: self.runner.drive(*args, expected_run_id=epoch, **kwargs)
            self.runner.lease.pause = lambda *args: self.runner.pause(*args, expected_run_id=epoch)
            self.runner.lease.turn = lambda *args: self.runner.turn(*args, expected_run_id=epoch)
            self.runner.lease.steer = lambda *args: self.runner.steer(*args, expected_run_id=epoch)

    def sync(self, safety):
        with self.lock:
            return self._sync(safety)

    def _is_authorized(self, safety):
        control = safety.get("operator_control") or {}
        return (
            safety.get("can_move") is True
            and safety.get("owner") == "navigation"
            and safety.get("state") == "ARMED"
            and (
                (safety.get("panel_control") or {}).get("holder") == self.panel_id
                or self.last_journey is not None
                and self.journey_id is None
                and isinstance((safety.get("panel_control") or {}).get("holder"), str)
                and bool((safety.get("panel_control") or {}).get("holder"))
            )
            and control.get("version") == 1
            and control.get("state") in {"qualifying", "active"}
            and isinstance(control.get("operation_id"), str)
        )

    def _journey_authority_lost(self, safety, control, authorized):
        runner = self.runner
        return (
            not authorized
            or runner.lease.latched
            or runner.generation != safety.get("generation")
            or control.get("operation_id") != self.operation
            or safety.get("arming_mode") != "journey"
            or (safety.get("journey") or {}).get("id") != self.journey_id
            or (safety.get("journey") or {}).get("recon")
            != (runner.lease.journey.recon.options if runner.lease.journey.recon is not None else None)
            or (safety.get("journey") or {}).get("active") is not True
        )

    def _retire_revoked_journey(self, safety):
        reported = safety.get("journey") or {}
        reason = reported.get("reason")
        own_terminal = reported.get("id") == self.journey_id and reported.get("active") is False
        self._end_journey(
            reason if own_terminal and isinstance(reason, str) and reason else "navigation_authority_lost"
        )

    def retire_stopped_request(self, meta, safety, failed_at, lease, generation):
        """A prior confirmed operator STOP wins over its cancelled host request."""
        now = time.time()

        def fresh_stamp(value):
            return type(value) in (int, float) and math.isfinite(value) and 0 < value <= now and now - value <= 3.0

        reported = safety.get("journey") or {}
        current_generation = safety.get("generation")
        observed = safety.get("observed_at")
        if not (
            self.enabled
            and fresh_stamp(failed_at)
            and fresh_stamp(observed)
            and safety.get("ready") is True
            and safety.get("stale") is False
            and safety.get("state") == "DISARMED"
            and safety.get("can_move") is False
            and safety.get("moving") is False
            and safety.get("owner") is None
            and safety.get("reason") == "operator_stop"
            and reported.get("active") is False
            and reported.get("state") == "stopped"
            and reported.get("reason") == "operator_stop"
            and type(reported.get("version")) is int
            and reported["version"] == 1
            and isinstance(current_generation, str)
            and current_generation
            and current_generation != generation
        ):
            return False
        acknowledgements = safety.get("recent_acks")
        if not isinstance(acknowledgements, list):
            return False
        confirmed = any(
            isinstance(ack, dict)
            and ack.get("accepted") is True
            and ack.get("source") == "manual"
            and ack.get("action") == "stop"
            and ack.get("status") == "executed"
            and ack.get("reason") == "stopped"
            and ack.get("generation") == current_generation
            and fresh_stamp(ack.get("observed_at"))
            and ack["observed_at"] <= failed_at
            and ack["observed_at"] <= observed
            for ack in acknowledgements
        )
        if not confirmed:
            return False
        with self.lock:
            runner = self.runner
            journey = lease.journey
            if (
                runner.lease is not lease
                or runner.run_id != meta.get("run_id")
                or runner.generation != generation
                or runner.policy["mode"] != "drive"
                or runner.input_failure is not None
                or runner.motion_failure is not None
                or lease.latched
                or journey is None
                or not journey.active
                or journey.context != meta.get("journey")
                or self.journey_id != reported.get("id")
                or journey.context["id"] != reported.get("id")
            ):
                return False
            # No request retry, permit renewal, rearm or motion submission.
            self._end_journey("operator_stop")
            return True

    def _restart_authority(self, safety, authorized):
        if self.last_journey is None or self.journey_id is not None or self.authorized or not authorized:
            return authorized, False
        # ARM alone or an old claim cannot restart a completed journey.
        intent = self.runner._live_intent(safety)
        if not intent or intent.get("generation") != safety.get("generation"):
            return False, False
        if intent.get("request_id") == (self.claim or {}).get("request_id"):
            return False, False
        if safety.get("arming_mode") == "journey":
            self._bind_journey(safety, intent)
            return True, True
        return authorized, False

    def _replace_authority(self, safety, control, authorized):
        runner = self.runner
        self.pause_reason = None if authorized else safety.get("reason") or control.get("reason")
        # The previous producer can no longer touch the newer generation.
        # Replace local freshness state; never reuse an old GO or clear count.
        runner.generation = safety.get("generation")
        self.operation = control.get("operation_id")
        runner.policy = {**runner.saved_policy, "mode": "drive" if authorized else "observe"}
        runner.run_id = uuid.uuid4().hex
        runner.sequence = 0
        runner.motion_sequence = safety.get("last_seq", -1)
        runner.pending_motion_acks.clear()
        runner.motion_started = False
        runner.motion_failure = None
        runner.turn_capture_after = None
        runner.startup_deadline = runner.clock() + 5
        self.qualification = self._qualification()
        self.qualified = False
        runner.lease = DecisionLease(
            runner.policy,
            runner.run_id,
            lambda *args, epoch=runner.run_id, **kwargs: runner.drive(*args, expected_run_id=epoch, **kwargs),
            lambda epoch=runner.run_id, generation=runner.generation: runner.stop(
                expected_run_id=epoch, expected_generation=generation
            ),
            runner.clock,
            pause=lambda *args, epoch=runner.run_id: runner.pause(*args, expected_run_id=epoch),
            feedback_wait=authorized,
            turn=lambda *args, epoch=runner.run_id: runner.turn(*args, expected_run_id=epoch),
            steer=lambda *args, epoch=runner.run_id: runner.steer(*args, expected_run_id=epoch),
        )

    def _sync(self, safety):
        runner = self.runner
        control = safety.get("operator_control") or {}
        authorized = self._is_authorized(safety)
        if self.journey_id is not None and self._journey_authority_lost(safety, control, authorized):
            self._retire_revoked_journey(safety)
            authorized = False
        authorized, rebound = self._restart_authority(safety, authorized)
        if rebound:
            return True
        if self.journey_id is not None:
            runner._check_executor_support(safety)
            runner._check_rejected_acks(safety)
            runner._check_pending_acks(safety)
            runner._check_navigation_intent(safety, runner._live_intent(safety))
        changed = runner.generation != safety.get("generation") or self.authorized != authorized
        if changed:
            self._replace_authority(safety, control, authorized)
        self.authorized = authorized
        if runner.clock() - self.last_claim >= 0.2:
            write_intent_status(
                "rider-venom-navigation.service",
                self.claim,
                active=True,
                data_ready=runner.fresh_frame_seen,
                navigation_ready=runner.fresh_frame_seen,
                operator_control_version=1,
            )
            self.last_claim = runner.clock()
        return authorized

    def _reset_lease(self, safety, *, authorized):
        runner = self.runner
        runner.generation = safety.get("generation")
        runner.policy = {**runner.saved_policy, "mode": "drive" if authorized else "observe"}
        runner.run_id = uuid.uuid4().hex
        runner.sequence = 0
        runner.motion_sequence = safety.get("last_seq", -1)
        runner.pending_motion_acks.clear()
        runner.motion_started = False
        runner.motion_failure = None
        runner.turn_capture_after = None
        runner.startup_deadline = runner.clock() + 5
        runner.run_started_monotonic = runner.clock()
        self.qualified = False
        runner.lease = DecisionLease(
            runner.policy,
            runner.run_id,
            lambda *args, epoch=runner.run_id, **kwargs: runner.drive(*args, expected_run_id=epoch, **kwargs),
            lambda epoch=runner.run_id, generation=runner.generation: runner.stop(
                expected_run_id=epoch, expected_generation=generation
            ),
            runner.clock,
            pause=lambda *args, epoch=runner.run_id: runner.pause(*args, expected_run_id=epoch),
            feedback_wait=authorized,
            turn=lambda *args, epoch=runner.run_id: runner.turn(*args, expected_run_id=epoch),
            steer=lambda *args, epoch=runner.run_id: runner.steer(*args, expected_run_id=epoch),
        )
        self.qualification = self._qualification()

    def _end_journey(self, reason):
        runner = self.runner
        lease = runner.lease
        journey = lease.journey
        journey.end(reason)
        self.last_journey = journey.snapshot()
        # This STOP is tied to the captured epoch/generation, never a new owner.
        runner.stop(expected_run_id=lease.run_id, expected_generation=runner.generation)
        runner._status(runner.last_result, terminal=True)
        self.journey_id = None
        self.authorized = False
        self.pause_reason = reason
        self._reset_lease({"generation": runner.generation, "last_seq": -1}, authorized=False)
        runner.intent = None

    def _bind_journey(self, safety, intent):
        runner = self.runner
        self._reset_lease(safety, authorized=True)
        runner.intent = intent
        runner.settings_revision, runner.calibration_digest = runner._check_navigation_intent(safety, intent)
        self.admit(safety, intent)
        self.last_claim = float("-inf")
        write_intent_status(
            "rider-venom-navigation.service",
            self.claim,
            active=True,
            data_ready=runner.fresh_frame_seen,
            navigation_ready=runner.fresh_frame_seen,
            operator_control_version=1,
        )

    def evidence(self, decision, frame_id, sequence, captured, *, expected_lease=None):
        with self.lock:
            if expected_lease is not None and self.runner.lease is not expected_lease:
                return None
            if not self.enabled or not self.authorized:
                return decision
            lease = self.runner.lease
            journey = lease.journey
            if journey is None or journey.validate_reply(decision):
                return self._evidence(decision, frame_id, sequence, captured)
        # Never wait on DecisionLease.lock while owning the lifecycle mutex:
        # an in-flight lease callback may itself be waiting to enter sync.
        lease.halt("navigation_journey_identity_mismatch")
        raise ComputeError("navigation_journey_identity_mismatch")

    def _evidence(self, decision, frame_id, sequence, captured):
        if self.qualified:
            if self.qualification.source_context(decision) == self.qualification.source:
                return decision
            self.qualified = False
            self.qualification.count = 0
        ready = self.qualification.accept(decision, frame_id, sequence, captured, self.runner.clock())
        if ready:
            self.qualified = True
            return {**decision, "clear_count": 3}
        # Qualification is observation only. Do not feed a stale/invalid frame to
        # DecisionLease: the separate executor consent and watchdog stay bounded.
        return {**decision, "action": "stop", "motion_reason": "awaiting_fresh_qualification"}

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        if not self.enabled:
            return {}
        count = self.qualification.count if self.qualification else 0
        journey = {}
        if self.journey_id is not None:
            journey = {"journey": self.runner.lease.journey.snapshot()}
        elif self.last_journey:
            journey = {"journey": self.last_journey}
        return {
            "operator_control_version": 1,
            "qualification_count": count,
            "operation_id": self.operation,
            "operator_pause_reason": self.pause_reason,
            **journey,
            "warm_navigation_version": 1,
            "warm_ready": self.runner.policy["mode"] == "observe"
            and self.runner.fresh_frame_seen
            and self.runner.last_source is not None,
            "warm_source": self.runner.last_source,
        }
