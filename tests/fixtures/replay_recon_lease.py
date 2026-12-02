"""Drive the real recon lease via recorded JSON events and in-memory outputs."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from apps.compute.decision_lease import DecisionLease  # noqa: E402
from apps.compute.journey import JourneyProgress  # noqa: E402


def send(data):
    print(json.dumps(data), flush=True)


def receive():
    return json.loads(sys.stdin.readline(16385))


def main():
    request = receive()
    now, outputs = [0.0], []
    lease = DecisionLease(
        request["config"],
        "paired-recon",
        lambda *args: outputs.append(("go", *args)),
        lambda: outputs.append(("halt",)),
        pause=lambda *args: outputs.append(("zero", *args)),
        steer=lambda *args: outputs.append(("steer", *args)),
        turn=lambda *args: outputs.append(("turn", *args)),
        clock=lambda: now[0],
        feedback_wait=True,
    )
    lease.journey = JourneyProgress(
        {"version": 1, "id": "paired-recon", "maneuver_epoch": 0},
        lease.clock,
        recon={"version": 1, "duration_s": 30},
    )
    for sequence in range(1, request["frames"] + 1):
        captured = sequence * 0.075
        now[0] = captured
        if not lease.tick():
            break
        journey, recon, settling = lease.frame_context(captured)
        motion_phase = "steer_wait" if settling else "ready"
        frame_id = f"paired-{sequence}"
        send(
            {
                "frame_id": frame_id,
                "sequence": sequence,
                "captured": captured,
                "journey": journey,
                "recon": recon,
                "motion_phase": motion_phase,
            }
        )
        decision = receive()
        now[0] = captured + 0.01
        lease.accept(decision, frame_id, sequence, captured)
        if lease.latched:
            break
    send({"outputs": outputs, "journey": lease.journey.snapshot(), "latched": lease.latched, "reason": lease.reason})


if __name__ == "__main__":
    main()
