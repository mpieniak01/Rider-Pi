"""Authenticated raw WAV playback; never loads a synthesis engine."""

import json
from contextlib import contextmanager

from flask import current_app, jsonify, request

from apps.compute.client import ComputeError
from common.agent_control import authenticate
from services.audio_playback import PlaybackManager


def _validate_ttl(raw):
    if not 1 <= len(raw) <= 5 or not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 60000:
        raise ValueError('playback_ttl_invalid')


def _playback_error_status(error, exc):
    if error == 'agent_control_unconfigured':
        return 503
    if error == 'agent_auth_required':
        return 401
    return exc.status if isinstance(exc, ComputeError) and exc.status else 400


@contextmanager
def presence_admission(raw_sample):
    from apps.voice.audio.interaction import audio_interaction
    from services.api_core.features_api import feature_manager
    from services.camera_pipeline import current_person_presence, validate_person_presence

    try:
        sample = json.loads(raw_sample) if 0 < len(raw_sample) <= 512 else None
        if not isinstance(sample, dict) or set(sample) != {"camera_session", "sequence", "captured_monotonic_ns"}:
            raise ValueError
    except (ValueError, RecursionError):
        raise ComputeError("presence_sample_invalid", 400) from None

    with audio_interaction(user_turn=False) as available:
        if not available:
            raise ComputeError("playback_voice_has_priority", 409)
        session, _ = validate_person_presence(sample)

        def available_audio_route():
            resources = feature_manager.resource_consumers()
            owners = set(resources.get("mic", ())) | set(resources.get("speaker", ()))
            return not owners - {"s13_venom_voice"}

        if not available_audio_route():
            raise ComputeError("playback_audio_owner_unavailable", 409)

        def continuing():
            return current_person_presence(session) is not None and available_audio_route()

        yield continuing


def play(*, proactive=False):
    manager = current_app.extensions['rider_audio_playback']
    received = manager.clock()
    try:
        authenticate(request.headers.get('Authorization', ''))
        if request.content_type != 'audio/wav':
            return jsonify({'ok': False, 'error': 'playback_wav_required'}), 415
        if request.content_length is None or not 0 < request.content_length <= 2 * 1024 * 1024:
            return jsonify({'ok': False, 'error': 'playback_input_size'}), 413
        raw = request.headers.get('X-Rider-Playback-TTL-Ms', '')
        _validate_ttl(raw)
        if proactive and int(raw) > 4500:
            raise ValueError('playback_ttl_invalid')
        args = (request.get_data(cache=False), request.headers.get('X-Rider-Playback-Id'), received + int(raw) / 1000)
        if proactive:
            with presence_admission(request.headers.get('X-Rider-Presence', '')) as continuing:
                result, code = manager.execute(*args, continuing=continuing)
        else:
            result, code = manager.execute(*args)
        return jsonify(result), code
    except OSError:
        return jsonify({'ok': False, 'error': 'playback_unavailable'}), 503
    except (ComputeError, ValueError) as exc:
        error = exc.code if isinstance(exc, ComputeError) else str(exc)
        return jsonify({'ok': False, 'error': error}), _playback_error_status(error, exc)


def cancel():
    try:
        authenticate(request.headers.get('Authorization', ''))
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {'playback_id'}:
            raise ValueError('playback_cancel_fields')
        result = current_app.extensions['rider_audio_playback'].cancel(body['playback_id'])
        return jsonify(result), 202 if result.get('pending') else 200
    except ValueError as exc:
        error = str(exc)
        status = 400
        if error == "agent_control_unconfigured":
            status = 503
        elif error == "agent_auth_required":
            status = 401
        return jsonify({"ok": False, "error": error}), status


def register(app, *, manager=None):
    app.extensions['rider_audio_playback'] = manager or PlaybackManager()
    app.add_url_rule('/api/voice/playback', 'rider_audio_play', play, methods=['POST'])
    app.add_url_rule(
        '/api/voice/playback/presence', 'rider_audio_presence', play, defaults={'proactive': True}, methods=['POST']
    )
    app.add_url_rule('/api/voice/playback/cancel', 'rider_audio_cancel', cancel, methods=['POST'])


def close(app):
    manager = app.extensions.get('rider_audio_playback')
    if manager is not None:
        return manager.close()
