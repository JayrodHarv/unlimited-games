from flask import Blueprint, Response, jsonify, request
from werkzeug.exceptions import BadRequest

from . import game_service
from .db import get_db

api = Blueprint("api", __name__)


def body():
    data = request.get_json()
    if not isinstance(data, dict):
        raise BadRequest("JSON body must be an object.")
    return data


@api.get("/health")
def health():
    get_db().execute("SELECT 1").fetchone()
    return jsonify(status="ok")


@api.get("/games")
def games():
    return jsonify(games=game_service.list_games())


@api.post("/games")
def create_game():
    return jsonify(game_service.create_game(body())), 201


@api.get("/games/<int:game_id>")
def get_game(game_id):
    return jsonify(game_service.get_game(game_id))


@api.post("/games/<int:game_id>/replay")
def replay_game(game_id):
    return jsonify(game_service.replay_game(game_id)), 201


@api.post("/games/<int:game_id>/moves")
def move(game_id):
    result = game_service.record_move(game_id, body())
    if "pending_roll" in result:
        return jsonify(result), 202
    return jsonify(result), 201 if result["ruling"]["consumes_turn"] else 200


@api.post("/games/<int:game_id>/moves/roll")
def roll_move(game_id):
    return jsonify(pending_roll=game_service.roll_dice(game_id, body().get("token")))


@api.post("/games/<int:game_id>/moves/resolve")
def resolve_move(game_id):
    result = game_service.resolve_roll(game_id, body().get("token"))
    return jsonify(result), 201 if result["ruling"]["consumes_turn"] else 200


@api.post("/games/<int:game_id>/moves/<int:turn_number>/audio")
def move_audio(game_id, turn_number):
    from .narration_service import turn_audio
    return Response(turn_audio(game_id, turn_number), mimetype="audio/wav")


@api.post("/games/<int:game_id>/status")
def game_status(game_id):
    return jsonify(game_service.refresh_game_status(game_id))


@api.post("/games/<int:game_id>/npcs")
def game_npcs(game_id):
    return jsonify(game_service.refresh_game_npcs(game_id))


@api.post("/games/<int:game_id>/conversations")
def start_conversation(game_id):
    return jsonify(game_service.start_conversation(game_id, body())), 201


@api.post("/games/<int:game_id>/conversations/<int:conversation_id>/messages")
def send_conversation_message(game_id, conversation_id):
    return jsonify(game_service.send_conversation_message(game_id, conversation_id, body())), 201


@api.post("/games/<int:game_id>/conversations/<int:conversation_id>/end")
def end_conversation(game_id, conversation_id):
    return jsonify(game_service.end_conversation(game_id, conversation_id))


@api.post("/games/<int:game_id>/notes")
def add_note(game_id):
    return jsonify(notes=game_service.add_note(game_id, body())), 201


@api.delete("/games/<int:game_id>/notes/<int:note_id>")
def delete_note(game_id, note_id):
    return jsonify(notes=game_service.delete_note(game_id, note_id))


@api.post("/ideas/draft")
def draft_idea():
    return jsonify(idea=game_service.draft_idea(body()))


@api.get("/ideas")
def ideas():
    return jsonify(ideas=game_service.list_ideas())


@api.post("/ideas")
def save_idea():
    return jsonify(game_service.save_idea(body())), 201


@api.post("/ideas/<int:idea_id>/instances")
def start_instance(idea_id):
    return jsonify(game_service.start_instance(idea_id, body())), 201


@api.put("/ideas/<int:idea_id>")
def update_idea(idea_id):
    return jsonify(game_service.update_idea(idea_id, body()))


@api.delete("/ideas/<int:idea_id>")
def delete_idea(idea_id):
    game_service.delete_idea(idea_id)
    return jsonify(deleted=True)


@api.put("/games/<int:game_id>")
def update_game(game_id):
    return jsonify(game_service.update_game(game_id, body()))


@api.delete("/games/<int:game_id>")
def delete_game(game_id):
    game_service.delete_game(game_id)
    return jsonify(deleted=True)


@api.get("/games/<int:game_id>/scene")
def get_scene(game_id):
    from .scene_service import current_scene
    return jsonify(scene=current_scene(game_id))


@api.post("/games/<int:game_id>/scene")
def update_scene(game_id):
    from .scene_service import update_scene
    data = body() if request.is_json else {}
    return jsonify(scene=update_scene(game_id, retry=data.get("retry") is True, turn=data.get("turn")))


@api.get("/games/<int:game_id>/scenes")
def get_scenes(game_id):
    from .scene_service import scene_history
    return jsonify(scenes=scene_history(game_id))


@api.get("/games/<int:game_id>/scene-images/<int:image_id>")
def get_scene_image(game_id, image_id):
    import base64
    from flask import Response
    from werkzeug.exceptions import NotFound
    row = get_db().execute("SELECT image_data FROM scene_images WHERE id = ? AND game_id = ?", (image_id, game_id)).fetchone()
    if not row:
        raise NotFound("Scene image not found.")
    header, data = row["image_data"].split(",", 1)
    return Response(base64.b64decode(data), mimetype=header[5:].split(";")[0])
