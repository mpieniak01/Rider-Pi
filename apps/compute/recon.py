"""Bounded local exploration over the existing journey and steering lease."""

from apps.safety.journey import validate_recon
from services.collision_geometry import evidence_valid, path_valid
from services.navigation_behavior import active, reply_valid

ADVANCE_PULSES = 4
SCAN_SAMPLES = 5
SETTLE_S = 0.1
SAMPLE_GAP_S = 0.5
SIDES = ("left", "right")
MAX_REMEMBERED_PLACES = 12
BLOCKED_REASONS = {
    "avoidance_near_guard",
    "avoidance_no_clear_maneuver",
    "avoidance_recess",
    "avoidance_selected_side_blocked",
}


def _place_id(decision):
    place = decision.get("recon_place")
    if (
        isinstance(place, dict)
        and set(place) == {"version", "id"}
        and type(place["version"]) is int
        and place["version"] == 1
        and type(place["id"]) is int
        and 1 <= place["id"] <= 65535
    ):
        return place["id"]
    return None


class ReconProgress:
    def __init__(self, options, clock, elapsed_s):
        self.options = validate_recon(options)
        self.deadline = clock() + max(0.0, self.options["duration_s"] - elapsed_s)
        self.phase = "advance"
        self.side = None
        self.scan_id = 0
        self.segments = 0
        self.turns = 0
        self._side_visits = dict.fromkeys(SIDES, 0)
        self._advance_pulses = 0
        self._settle_until = float("-inf")
        self._scanned_sides = set()
        self._examined = 0
        self._qualified = 0
        self._last_scan_at = None
        self._blocked = 0
        self._blocked_at = None
        self._place = None
        self._place_turns = {}
        self.revisits = 0

    def request(self):
        return {"version": self.options["version"], "scan_id": self.scan_id, "side": self.side}

    def snapshot(self):
        return {
            **self.request(),
            **self.options,
            "phase": self.phase,
            "segments": self.segments,
            "turns": self.turns,
            "places": len(self._place_turns),
            "revisits": self.revisits,
        }

    def echo_matches(self, decision):
        echo = decision.get("recon")
        return (
            isinstance(echo, dict)
            and type(echo.get("version")) is int
            and type(echo.get("scan_id")) is int
            and echo == self.request()
        )

    def settling(self, captured):
        return captured <= self._settle_until

    def _select_side(self, side):
        if self.side != side:
            self.scan_id += 1
        self.side = side
        self._examined = self._qualified = 0
        self._last_scan_at = None

    def advanced(self, permit_end, *, obstacle_recovery):
        self.phase = "advance"
        if obstacle_recovery:
            return
        self._advance_pulses += 1
        if self._advance_pulses >= ADVANCE_PULSES:
            self._advance_pulses = 0
            self.segments += 1
            self.phase = "scan"
            self._scanned_sides.clear()
            self._place = None
            self._settle_until = permit_end + SETTLE_S
            self._select_side(min(SIDES, key=self._side_visits.get))

    def obstacle(self):
        self.phase = "advance"
        self._select_side(None)
        self._advance_pulses = 0

    def corrected(self, permit_end, *, survey_turn, decision):
        if survey_turn:
            self._side_visits[self.side] += 1
            self.turns += 1
            if self._place is not None and _place_id(decision) == self._place:
                turns = self._place_turns.pop(self._place, set())
                self._place_turns[self._place] = turns | {self.side}
                if len(self._place_turns) > MAX_REMEMBERED_PLACES:
                    self._place_turns.pop(next(iter(self._place_turns)))
        self.phase = "settling"
        self._settle_until = permit_end + SETTLE_S
        self._select_side(None)
        self._advance_pulses = 0
        self._reset_blockage()

    def _reset_blockage(self):
        self._blocked = 0
        self._blocked_at = None

    def _blocking_observation(self, decision, captured):
        reason = decision.get("motion_reason")
        return (
            decision.get("action") == "stop"
            and decision.get("state") == "obstacle"
            and isinstance(reason, str)
            and reason in BLOCKED_REASONS
            and not self.settling(captured)
        )

    def observe(self, decision, captured):
        if not self._blocking_observation(decision, captured):
            self._reset_blockage()

    def _obstacle_stop(self, decision, captured):
        self.obstacle()
        if not self._blocking_observation(decision, captured):
            return None
        if self._blocked_at is None or not 0 < captured - self._blocked_at <= SAMPLE_GAP_S:
            self._blocked = 0
        self._blocked_at = captured
        self._blocked += 1
        return "recon_no_safe_exit" if self._blocked >= SCAN_SAMPLES else None

    def _prefer_unvisited_side(self, config, decision):
        place = _place_id(decision)
        if self._place is not None or place is None or not self._clear_evidence(config, decision):
            return False
        self._place = place
        visited = self._place_turns.get(place)
        if not visited:
            return False
        self.revisits += 1
        candidates = set(SIDES) - visited - self._scanned_sides
        if self.side not in visited or not candidates:
            return False
        self._select_side(next(side for side in SIDES if side in candidates))
        return True

    @staticmethod
    def _temporal_clear(config, decision):
        if not active(config):
            return True
        temporal = decision.get("temporal")
        if not isinstance(temporal, dict) or temporal.get("state") != "clear":
            return False
        spatial = temporal.get("spatial")
        return (
            isinstance(spatial, dict)
            and spatial.get("valid") is True
            and spatial.get("hard_stop") is not True
            and reply_valid(config, {**decision, "action": "go"})
        )

    def _clear_evidence(self, config, decision, *, side=None):
        return (
            decision.get("state") == "clear"
            and decision.get("raw_state", "clear") == "clear"
            and decision.get("model_sha256") == config["model_sha256"]
            and type(decision.get("farther_outlier_pixels")) is int
            and decision["farther_outlier_pixels"] == 0
            and evidence_valid(config, decision)
            and (side is None or self._temporal_clear(config, decision))
            and all(
                path_valid(decision, key)
                and type(decision["paths"][key].get("farther_outlier_pixels")) is int
                and decision["paths"][key]["farther_outlier_pixels"] == 0
                for key in ("center", "guard", *((side,) if side is not None else ()))
            )
        )

    def may_steer(self, config, decision, captured):
        return (
            self.phase == "scan"
            and self.side is not None
            and decision["action"] == "steer_" + self.side
            and not self.settling(captured)
            and self._qualified >= 2
            and self._last_scan_at is not None
            and 0 < captured - self._last_scan_at <= SAMPLE_GAP_S
            and self._clear_evidence(config, decision, side=self.side)
        )

    def paused(self, config, decision, captured):
        reason = decision.get("motion_reason")
        if decision.get("state") == "obstacle":
            return self._obstacle_stop(decision, captured)
        if self.side is None or self.settling(captured):
            return None
        if reason == "recon_scanning" and self._prefer_unvisited_side(config, decision):
            return None
        consecutive = self._last_scan_at is None or 0 < captured - self._last_scan_at <= SAMPLE_GAP_S
        self._last_scan_at = captured
        self._examined += 1
        count = decision.get("maneuver_clear_count")
        if (
            reason == "recon_scanning"
            and type(count) is int
            and count in {1, 2}
            and self._clear_evidence(config, decision, side=self.side)
        ):
            self._qualified = min(count, self._qualified + 1) if consecutive else 1
        else:
            self._qualified = 0
        if self._examined < SCAN_SAMPLES:
            return None
        self._scanned_sides.add(self.side)
        alternate = next((side for side in SIDES if side not in self._scanned_sides), None)
        self._select_side(alternate)
        if alternate is None:
            self.phase = "advance"
        return None
