"""Recon admission through the real routes, service transaction, and motion gate."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from flask import Flask
from journey_fakes import arm, goal
from motion_fakes import executor as executor
from test_axis_guidance import guided
from test_held_motion import advance
from test_navigation_trial import world as world
from test_operator_direction_intervention import gesture

from apps.compute import stream_prepare
from services import camera_pipeline_store
from services.api_core import features_api, rider_routes
from services.camera_pipeline import CameraPipeline
from services.navigation_journey import NavigationJourney

RECON = {"version": 1, "duration_s": 45}
JOURNEY_PATH = "/api/navigation/journey"
TRIAL_PATH = "/api/navigation/trial"
CAMERA_PATH = "/api/resource/camera/pipeline"


def journey_start(world, **changes):
    return world.body(**{"journey_version": 1, "operator_control_version": 1, "panel_id": "operator", **changes})


@pytest.fixture
def rig(world, monkeypatch, tmp_path):
    monkeypatch.setenv("RIDER_CAMERA_PIPELINE_CONFIG", str(tmp_path / "camera.json"))
    monkeypatch.setenv("RIDER_CAMERA_PIPELINE_RUNTIME", str(tmp_path / "camera-runtime"))
    cap = {
        "navigation_journey_version": 1,
        "navigation_recon_version": 1,
        "collision_geometry_v1": True,
        "axis_guidance_v1": True,
    }
    reads = []
    config = guided("steer")
    config["mode"] = "observe"
    world.config_path.write_text(json.dumps(config))
    world.gate.clock = lambda: world.elapsed

    def host_status(_opener, request, *_):
        reads.append(request.full_url)
        return cap.copy()

    monkeypatch.setattr(stream_prepare, "native", lambda: False)
    monkeypatch.setattr(
        stream_prepare,
        "_stream_setup",
        lambda *_args, **_kwargs: ({"device_id": "fixture", "token": "fixture"}, object(), "http://127.0.0.1"),
    )
    monkeypatch.setattr(stream_prepare, "_read_stream_status", host_status)

    def producer_status():
        row = world.status()
        if not row:
            return row
        journey = {**world.gate.journey.snapshot(), "maneuver_epoch": 0}
        if journey.get("recon"):
            journey["recon"] = {
                **journey["recon"],
                "phase": "advance",
                "scan_id": 0,
                "side": None,
                "segments": 0,
                "turns": 0,
            }
        return {**row, "journey": journey}

    starter = NavigationJourney(
        world.manager,
        safety=world.safety,
        submit=world.submit,
        settings=lambda: {"revision": 3},
        status=producer_status,
        clock=lambda: world.elapsed,
        sleep=world.sleep,
    )
    monkeypatch.setattr(features_api, "feature_manager", world.manager)
    app = Flask(__name__)
    app.extensions.update(rider_navigation_journey=starter, rider_navigation_trial=world.trial)
    rider_routes.register_compute(app)
    return world, app, starter, cap, reads


def test_recon_uses_existing_journey_with_its_own_intent_and_duration(rig):
    world, app, _, _, reads = rig
    client = app.test_client()
    config = client.get("/api/navigation/config")
    assert type(config.json["navigation_recon_version"]) is int
    assert config.json["navigation_recon_version"] == 1

    body = journey_start(world, recon=RECON)
    response = client.post(JOURNEY_PATH, json=body)
    assert response.status_code == 200, response.json
    journey = response.json["status"]["journey"]
    assert journey["id"] == body["request_id"]
    assert journey["active"] is True
    assert journey["recon"]["version"] == RECON["version"]
    assert journey["recon"]["duration_s"] == RECON["duration_s"]
    assert journey["recon"]["phase"] == "advance"
    assert world.gate.journey.snapshot()["recon"] == RECON
    assert [row["action"] for row in world.commands] == ["arm"]
    assert world.commands[0]["recon"] == RECON
    assert world.commands[0]["journey_id"] == body["request_id"]
    assert world.commands[0]["generation"] == response.json["status"]["generation"]
    assert reads and all(url.endswith("/vision/status") for url in reads)


@pytest.mark.parametrize(
    "bad_recon",
    [
        {},
        None,
        {"version": True, "duration_s": 45},
        {"version": 2, "duration_s": 45},
        {"version": 1, "duration_s": True},
        {"version": 1, "duration_s": "45"},
        {"version": 1, "duration_s": 45.0},
        {"version": 1, "duration_s": 14},
        {"version": 1, "duration_s": 121},
        {"version": 1, "duration_s": 45, "trusted": True},
    ],
)
def test_invalid_recon_envelope_is_rejected_before_hardware_preparation(rig, bad_recon):
    world, app, _, _, reads = rig
    response = app.test_client().post(JOURNEY_PATH, json=journey_start(world, recon=bad_recon))
    assert response.status_code == 400, response.json
    assert response.json["error"] == "navigation_recon_invalid"
    assert world.actions == world.commands == reads == []


@pytest.mark.parametrize("unsupported", ["legacy", "rotate_then_drive"])
def test_recon_needs_accepted_curved_geometry_before_starting_any_service(rig, unsupported):
    world, app, _, _, reads = rig
    config = guided("rotate_then_drive")
    config["mode"] = "observe"
    if unsupported == "legacy":
        config["avoidance"]["geometry"].pop("collision")
    world.config_path.write_text(json.dumps(config))

    response = app.test_client().post(JOURNEY_PATH, json=journey_start(world, recon=RECON))
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_recon_geometry_required"
    assert world.actions == world.commands == reads == []


@pytest.mark.parametrize("host_capability", [None, True, 2])
def test_old_host_cannot_arm_recon_even_if_standard_journey_is_supported(rig, host_capability):
    world, app, _, cap, reads = rig
    cap["navigation_recon_version"] = host_capability
    response = app.test_client().post(JOURNEY_PATH, json=journey_start(world, recon=RECON))
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_recon_update_required"
    assert reads
    assert world.commands == []
    assert world.gate.state == "DISARMED"


def test_old_executor_cannot_prepare_recon(rig):
    world, app, starter, _, reads = rig
    actual_safety = starter.safety
    starter.safety = lambda: {**actual_safety(), "navigation_recon_version": True}

    response = app.test_client().post(JOURNEY_PATH, json=journey_start(world, recon=RECON))
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_recon_update_required"
    assert world.actions == world.commands == reads == []


@pytest.mark.parametrize("running", ["manual", "journey", "trial"])
def test_recon_start_cannot_replace_existing_motion_owner(rig, running):
    world, app, _, _, reads = rig
    client = app.test_client()
    if running == "manual":
        assert world.arm_manual()[0]["ok"]
    else:
        body = journey_start(world) if running == "journey" else world.body()
        assert client.post(JOURNEY_PATH if running == "journey" else TRIAL_PATH, json=body).status_code == 200
    before = (world.gate.generation, world.gate.owner, world.gate.lease_deadline)
    actions, commands, host_reads = world.actions.copy(), world.commands.copy(), reads.copy()

    response = client.post(JOURNEY_PATH, json=journey_start(world, request_id="other-start", recon=RECON))
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_motion_task_active"
    assert (world.gate.generation, world.gate.owner, world.gate.lease_deadline) == before
    assert (world.actions, world.commands, reads) == (actions, commands, host_reads)


@pytest.mark.parametrize("next_mode", ["journey", "trial", "recon"])
def test_second_motion_start_preserves_active_recon(rig, next_mode):
    world, app, _, _, reads = rig
    client = app.test_client()
    body = journey_start(world, recon=RECON)
    assert client.post(JOURNEY_PATH, json=body).status_code == 200
    before = (world.gate.generation, world.gate.lease_deadline)
    actions, commands, host_reads = world.actions.copy(), world.commands.copy(), reads.copy()
    changes = {"request_id": "other-start"}
    if next_mode == "recon":
        changes["recon"] = RECON
    next_body = world.body(**changes) if next_mode == "trial" else journey_start(world, **changes)

    response = client.post(TRIAL_PATH if next_mode == "trial" else JOURNEY_PATH, json=next_body)
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_motion_task_active"
    assert (world.gate.generation, world.gate.lease_deadline) == before
    assert world.gate.journey.id == body["request_id"]
    assert world.gate.journey.active
    assert (world.actions, world.commands, reads) == (actions, commands, host_reads)


@pytest.mark.parametrize("recon_first", [False, True])
def test_competing_start_during_camera_reservation_admits_one_mission(rig, recon_first):
    world, app, starter, _, reads = rig
    preparing, competing = Event(), Event()

    def hold_first_preparation(_unit, action):
        if action == "start" and not preparing.is_set():
            preparing.set()
            assert competing.wait(3.0)

    world.hook = hold_first_preparation
    second_starter = world.trial if recon_first else starter
    baseline_safety = second_starter.safety

    def second_arrival():
        safety = baseline_safety()
        competing.set()
        return safety

    second_starter.safety = second_arrival

    def submit(request_id, recon):
        body = journey_start(world, request_id=request_id, recon=RECON) if recon else world.body(request_id=request_id)
        return app.test_client().post(JOURNEY_PATH if recon else TRIAL_PATH, json=body)

    def start_second():
        assert preparing.wait(3.0)
        return submit("second", not recon_first)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, "first", recon_first)
        second = pool.submit(start_second)
        first_response, second_response = first.result(timeout=6.0), second.result(timeout=6.0)
    assert first_response.status_code == 200, first_response.json
    assert second_response.status_code == 409, second_response.json
    assert second_response.json["error"] in {"navigation_motion_task_active", "navigation_trial_authority_changed"}
    assert [row["action"] for row in world.commands] == ["arm"]
    assert world.gate.owner == "navigation"
    if recon_first:
        assert world.gate.journey.snapshot()["id"] == "first"
    else:
        assert world.gate.arming_mode == "timed"
    assert len(reads) == 1


def test_stop_during_recon_camera_preparation_prevents_a_late_arm(rig):
    world, app, _, _, reads = rig

    def stop_on_first_service_start(_unit, action):
        if action == "start" and world.gate.reason != "operator_stop":
            assert world.gate.authorize({"action": "stop"})[0]

    world.hook = stop_on_first_service_start
    response = app.test_client().post(JOURNEY_PATH, json=journey_start(world, recon=RECON))
    assert response.status_code == 409, response.json
    assert response.json["error"] == "navigation_trial_cancelled"
    assert world.gate.state == "DISARMED"
    assert not world.gate.journey.active
    assert not world.commands
    assert not reads


@pytest.mark.parametrize(
    "camera_use,expected", [("reconfigure", 409), ("activate_legacy", 409), ("share_existing", 200)]
)
def test_camera_access_preserves_active_recon_during_zero_output(rig, camera_use, expected):
    world, app, _, _, _ = rig
    world.manager.safety_status = lambda: {**world.safety(), "moving": False, "output": {"lx": 0, "az": 0}}
    app.extensions["rider_camera_pipeline"] = CameraPipeline(
        world.manager,
        capability_fn=lambda: {
            "analysis_locations": ["local", "venom"],
            "local_engines": ["canny"],
            "remote_transports": ["snapshots", "mjpeg"],
            "stream_drive_supported": True,
        },
    )
    if camera_use == "share_existing":
        camera_pipeline_store.write(camera_pipeline_store.snapshot())

    client = app.test_client()
    assert client.post(JOURNEY_PATH, json=journey_start(world, recon=RECON)).status_code == 200
    generation = world.gate.generation
    actions, commands = world.actions.copy(), world.commands.copy()
    profile = camera_pipeline_store.snapshot()

    assert client.get(CAMERA_PATH).status_code == 200
    body = {
        "contract_version": 1,
        "request_id": "camera-while-recon",
        "expected_revision": profile["revision"],
        "action": "start",
    }
    if camera_use == "reconfigure":
        body.update(action="configure", profile={**profile["profile"], "remote_transport": "mjpeg"})
    response = client.post(CAMERA_PATH, json=body)
    assert response.status_code == expected, response.json
    if expected == 409:
        assert response.json["error"] == "navigation_motion_task_active"
    assert camera_pipeline_store.snapshot() == profile
    assert world.gate.generation == generation
    assert world.gate.journey.active
    assert (world.actions, world.commands) == (actions, commands)


def test_executor_stops_recon_at_absolute_deadline_with_fresh_feedback(executor):
    instance, clock = executor
    limit = 15
    assert arm(instance, recon={"version": 1, "duration_s": limit})["status"] == "executed"
    deadline = clock() + limit
    for _ in range(149):
        assert instance.apply(goal(instance, clock))["status"] == "accepted"
        advance(instance, clock, 0.1)
        assert instance.gate.state == "ARMED"
    assert deadline - clock() == pytest.approx(0.1)
    final_goal = goal(instance, clock, duration=0.15)
    assert instance.apply(final_goal)["status"] == "accepted"
    assert instance.gate.lease_deadline <= deadline
    advance(instance, clock, 0.12)

    assert instance.gate.state == "DISARMED"
    assert instance.controller.stopped
    journey = instance.gate.journey.snapshot()
    assert journey["reason"] == "recon_time_limit"
    assert journey["state"] == "completed"
    assert journey["active"] is False
    assert instance.apply(final_goal)["status"] == "rejected"


@pytest.mark.parametrize("interrupt", ["stop", "estop", "manual"])
def test_operator_interruption_outranks_recon_and_drops_inflight_goal(executor, interrupt):
    instance, clock = executor
    assert arm(instance, recon=RECON)["status"] == "executed"
    running = goal(instance, clock, request_id="previous-recon-pulse")
    assert instance.apply(running)["status"] == "accepted"
    late = goal(instance, clock, request_id="late-recon-pulse")
    if interrupt == "manual":
        assert instance.apply(gesture(instance))["status"] == "accepted"
        assert instance.gate.owner == "manual"
    else:
        assert instance.apply({"action": interrupt})["status"] == "executed"
        assert instance.gate.state == ("ESTOP" if interrupt == "estop" else "DISARMED")
        assert instance.controller.stopped

    successor_generation = instance.gate.generation
    assert successor_generation != late["generation"]
    assert instance.gate.journey.snapshot()["active"] is False
    assert instance.apply(late)["status"] == "rejected"
    assert instance.gate.generation == successor_generation
    if interrupt == "stop":
        assert arm(instance, journey_id="next-normal-journey", request_id="next-arm")["status"] == "executed"
        assert instance.gate.journey.snapshot()["id"] == "next-normal-journey"
        assert "recon" not in instance.gate.journey.snapshot()
        assert instance.apply(late)["status"] == "rejected"
        assert instance.gate.journey.active
