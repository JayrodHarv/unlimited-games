"""Generate and cache spoken audio for saved moves."""
import io
import json
import os
import threading
import wave
from urllib.error import URLError
from urllib.request import Request, urlopen

from werkzeug.exceptions import BadGateway, Conflict, NotFound, ServiceUnavailable

from .db import get_db

_pending = set()
_guard = threading.Lock()
_input_limit = 4096
_audio_limit = 16 * 1024 * 1024


def _speech_chunks(text):
    while len(text) > _input_limit:
        split = text.rfind(" ", _input_limit // 2, _input_limit + 1)
        if split < 0:
            split = _input_limit
        yield text[:split].strip()
        text = text[split:].lstrip()
    yield text


def generate_audio(text):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ServiceUnavailable("Spoken narration needs OPENAI_API_KEY configured on the server.")
    model = os.environ.get("OPENAI_TTS_MODEL", "").strip() or "gpt-4o-mini-tts"
    voice = os.environ.get("OPENAI_TTS_VOICE", "").strip() or "cedar"
    output = io.BytesIO()
    try:
        with wave.open(output, "wb") as audio:
            audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            for chunk in _speech_chunks(text):
                payload = {"model": model, "voice": voice, "input": chunk, "response_format": "pcm"}
                if model.startswith("gpt-4o-mini-tts"):
                    payload["instructions"] = "Narrate the game in a calm, clear voice at a measured pace."
                req = Request("https://api.openai.com/v1/audio/speech", data=json.dumps(payload).encode(),
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
                with urlopen(req, timeout=30) as response:
                    frames = response.read(_audio_limit + 1)
                if not frames or len(frames) > _audio_limit or len(frames) % 2:
                    raise ValueError("Invalid speech audio")
                audio.writeframes(frames)
    except (URLError, OSError, ValueError, wave.Error):
        raise BadGateway("Could not generate narration audio. Please try again.") from None
    return output.getvalue()


def turn_audio(game_id, turn_number):
    identity = (game_id, turn_number)
    connection = get_db()
    with _guard:
        move = connection.execute(
            "SELECT m.id, m.referee_response, a.audio_data FROM moves m "
            "LEFT JOIN move_audio a ON a.move_id = m.id WHERE m.game_id = ? AND m.turn_number = ?", identity,
        ).fetchone()
        if move is None or not (move["referee_response"] or "").strip():
            raise NotFound("There is no saved narration for this turn.")
        if move["audio_data"] is not None:
            return move["audio_data"]
        if identity in _pending:
            raise Conflict("Narration is already being generated for this turn. Please try again shortly.")
        _pending.add(identity)
    try:
        audio = generate_audio(move["referee_response"].strip())
        with connection:
            cursor = connection.execute(
                "INSERT INTO move_audio (move_id, audio_data) SELECT id, ? FROM moves "
                "WHERE id = ? AND game_id = ? AND turn_number = ? AND referee_response = ?",
                (audio, move["id"], *identity, move["referee_response"]),
            )
            if cursor.rowcount != 1:
                raise NotFound("This turn is no longer available.")
        return audio
    finally:
        with _guard:
            _pending.discard(identity)
