"""Database operations. Game-specific rule enforcement can be added here."""
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from uuid import uuid4

from flask import current_app, has_app_context
from werkzeug.exceptions import BadGateway, BadRequest, Conflict, NotFound, ServiceUnavailable

from .db import get_db

_resolving_rolls = set()
_roll_guard = threading.Lock()
MYSTERY_ENDING = (
    "When you have enough evidence, make a final accusation. Name the person you suspect, explain "
    "their motive and how they carried out the crime, and cite the clues that support your theory. "
    "The referee evaluates the accusation under the game rules."
)
_mystery_terms = re.compile(r"\b(?:mystery|whodunit|detectives?|suspects?|culprits?|murders?|accusation)\b", re.I)


def is_mystery(genre, description):
    if genre and genre.casefold() != "surprise me":
        return genre.casefold() == "mystery"
    return bool(_mystery_terms.search(description))


def public_idea(idea):
    description = " ".join(idea[field] for field in ("title", "premise", "objective", "setup", "ending"))
    if is_mystery(idea.get("genre"), description):
        return {**idea, "genre": "Mystery", "ending": MYSTERY_ENDING}
    return idea


def mystery_rule_parts(rules, title, genre=None):
    public, separator, ending = rules.rpartition("\n\nEnding\n")
    headings = ("\n\nObjective\n", "\n\nSetup\n", "\n\nTurns\n", "\n\nRules\n")
    if (separator and public.startswith("Premise\n") and all(heading in public for heading in headings)
            and is_mystery(genre, title + " " + rules)):
        return public, ending
    return None


def require_text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise BadRequest(f"{name} must be nonempty text, at most {limit} characters.")
    return value.strip()


def game_dict(row):
    game = dict(row)
    game["players"] = json.loads(game.pop("players_json"))
    parts = mystery_rule_parts(game["rules"], game["title"], game["genre"])
    if parts:
        game["rules"] = parts[0] + "\n\nEnding\n" + MYSTERY_ENDING
    return game


def referee_game(game):
    raw_rules = get_db().execute("SELECT rules FROM games WHERE id = ?", (game["id"],)).fetchone()
    if raw_rules:
        parts = mystery_rule_parts(raw_rules["rules"], game["title"], game["genre"])
        if parts and parts[1] != MYSTERY_ENDING:
            return {**game, "private_solution": parts[1]}
    return game


def list_games():
    return [game_dict(row) for row in get_db().execute("SELECT * FROM games ORDER BY id DESC")]


def list_notes(game_id):
    return [dict(note) for note in get_db().execute(
        "SELECT id, text FROM game_notes WHERE game_id = ? ORDER BY id DESC", (game_id,)
    )]


def list_conversations(game_id):
    connection = get_db()
    rows = connection.execute(
        "SELECT id, game_id, after_turn, player, npc_name, location, status, created_at, ended_at "
        "FROM npc_conversations WHERE game_id = ? ORDER BY id",
        (game_id,),
    ).fetchall()
    if not rows:
        return []
    messages_by_conv = {row["id"]: [] for row in rows}
    msg_rows = connection.execute(
        "SELECT m.id, m.conversation_id, m.sender_type, m.sender_name, m.content, m.created_at "
        "FROM npc_messages m JOIN npc_conversations c ON c.id = m.conversation_id "
        "WHERE c.game_id = ? ORDER BY m.id",
        (game_id,),
    ).fetchall()
    for msg in msg_rows:
        messages_by_conv[msg["conversation_id"]].append({
            "id": msg["id"],
            "sender_type": msg["sender_type"],
            "sender_name": msg["sender_name"],
            "content": msg["content"],
            "created_at": msg["created_at"],
        })
    return [{**dict(row), "messages": messages_by_conv[row["id"]]} for row in rows]


def get_game(game_id):
    row = get_db().execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        raise NotFound("Game not found.")
    game = game_dict(row)
    game["moves"] = [dict(move) for move in get_db().execute(
        "SELECT * FROM moves WHERE game_id = ? ORDER BY turn_number", (game_id,)
    )]
    for move in game["moves"]:
        move["dice_roll"] = json.loads(move["dice_roll"]) if move["dice_roll"] else None
    game["pending_roll"] = pending_roll(game_id)
    game["notes"] = list_notes(game_id)
    game["conversations"] = list_conversations(game_id)
    game["active_conversation"] = next(
        (conv for conv in reversed(game["conversations"]) if conv["status"] == "active"),
        None,
    )
    return game


def add_note(game_id, data):
    text = require_text(data.get("text"), "Note", 500)
    connection = get_db()
    with connection:
        cursor = connection.execute(
            "INSERT INTO game_notes (game_id, text) SELECT id, ? FROM games WHERE id = ?",
            (text, game_id),
        )
        if cursor.rowcount == 0:
            raise NotFound("Game not found.")
        return list_notes(game_id)


def delete_note(game_id, note_id):
    connection = get_db()
    with connection:
        cursor = connection.execute(
            "DELETE FROM game_notes WHERE game_id = ? AND id = ?", (game_id, note_id)
        )
        if cursor.rowcount == 0:
            raise NotFound("Note not found in this session.")
        return list_notes(game_id)


def validate_players(players):
    if not isinstance(players, list) or len(players) != 1:
        raise BadRequest("All games are single-player; provide exactly one player name.")
    return [require_text(players[0], "Player name", 80)]


def create_game(data, commit=True, genre=None):
    title = require_text(data.get("title"), "Title", 120)
    rules = require_text(data.get("rules"), "Rules", 10000)
    players = validate_players(data.get("players"))
    connection = get_db()
    cursor = connection.execute(
        "INSERT INTO games (title, rules, players_json, genre) VALUES (?, ?, ?, ?)",
        (title, rules, json.dumps(players), genre),
    )
    if commit:
        connection.commit()
    return get_game(cursor.lastrowid)


def pending_roll(game_id):
    row = get_db().execute("SELECT * FROM pending_rolls WHERE game_id = ?", (game_id,)).fetchone()
    if row is None:
        return None
    return {"token": row["token"], "player": row["player"], "action": row["action"],
            **json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None}


def require_pending_roll(pending, token):
    if pending is None or pending["token"] != token:
        raise Conflict("This dice request is no longer active. Reopen the session to see the current turn.")


def roll_dice(game_id, token):
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        pending = pending_roll(game_id)
        require_pending_roll(pending, token)
        if pending["result"] is None:
            groups = []
            total = pending["modifier"]
            for group in pending["dice"]:
                values = [secrets.randbelow(group["sides"]) + 1 for _ in range(group["count"])]
                subtotal = {"all": sum, "highest": max, "lowest": min}[group["keep"]](values)
                groups.append({**group, "values": values, "subtotal": subtotal})
                total += subtotal
            pending["result"] = {"dice": groups, "modifier": pending["modifier"], "total": total}
            connection.execute("UPDATE pending_rolls SET result_json = ? WHERE game_id = ?",
                               (json.dumps(pending["result"]), game_id))
    return pending


def check_move_snapshot(current, before):
    if any(current[key] != before[key] for key in ("title", "rules", "players", "moves", "created_at", "pending_roll", "outcome")):
        raise Conflict("The game changed while the move was being reviewed. Reopen the session to see the current turn.")


def record_move(game_id, data):
    player = require_text(data.get("player"), "Player", 80)
    action = require_text(data.get("action"), "Action", 5000)
    from .ai_client import referee_move
    game = get_game(game_id)
    if game["outcome"]:
        raise Conflict("This game is over. Play again to start a new session.")
    if game["pending_roll"]:
        raise Conflict("Finish the pending dice roll before submitting another move.")
    if game["active_conversation"]:
        raise Conflict("End the active NPC conversation before submitting a move.")
    if player not in game["players"]:
        raise BadRequest("Player must belong to this game.")
    ruling = referee_move(referee_game(game), player, action)
    if "roll_required" not in ruling:
        return finish_move(game, player, action, ruling)
    token = uuid4().hex
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        check_move_snapshot(get_game(game_id), game)
        connection.execute(
            "INSERT INTO pending_rolls (game_id, token, player, action, request_json) VALUES (?, ?, ?, ?, ?)",
            (game_id, token, player, action, json.dumps(ruling["roll_required"])),
        )
    return {"pending_roll": pending_roll(game_id)}


def resolve_roll(game_id, token):
    from .ai_client import referee_move

    game = get_game(game_id)
    pending = game["pending_roll"]
    require_pending_roll(pending, token)
    if pending["result"] is None:
        raise Conflict("Roll the dice before resolving this move.")
    with _roll_guard:
        if game_id in _resolving_rolls:
            raise Conflict("This move is already being resolved.")
        _resolving_rolls.add(game_id)
    try:
        require_pending_roll(pending_roll(game_id), token)
        roll = {**pending["result"], "reason": pending["reason"]}
        ruling = referee_move(referee_game(game), pending["player"], pending["action"], roll)
        return finish_move(game, pending["player"], pending["action"], {**ruling, "dice_roll": roll})
    finally:
        with _roll_guard:
            _resolving_rolls.discard(game_id)


def record_dev_log(source, level, message, game_id=None, turn_number=None):
    logger = current_app.logger if has_app_context() else logging.getLogger(__name__)
    log_fn = getattr(logger, level.lower(), logger.warning)
    log_fn("[%s] game=%s turn=%s: %s", source, game_id, turn_number, message)
    connection = get_db()
    text = str(message)[:2000]
    try:
        with connection:
            connection.execute(
                "INSERT INTO dev_logs (game_id, turn_number, source, level, message) VALUES (?, ?, ?, ?, ?)",
                (game_id, turn_number, source, level.upper(), text),
            )
    except sqlite3.IntegrityError:
        with connection:
            connection.execute(
                "INSERT INTO dev_logs (game_id, turn_number, source, level, message) VALUES (?, ?, ?, ?, ?)",
                (None, turn_number, source, level.upper(), text),
            )


def finish_move(game, player, action, ruling):
    from .ai_client import combine_turn_response, generate_npc_responses, narrate_move

    game_id = game["id"]
    ruling = {**ruling, "consumes_turn": ruling["accepted"] and ruling.get("consumes_turn", True)}
    ruling["outcome"] = ruling.get("outcome") if ruling["consumes_turn"] else None

    npc_responses = None
    if ruling["consumes_turn"]:
        try:
            npc_responses = generate_npc_responses(referee_game(game), player, action, ruling)
        except Exception as error:
            record_dev_log(
                "gemini_npc",
                "warning",
                f"Gemini NPC call failed ({type(error).__name__}: {error}); falling back to narrator-only.",
                game_id=game_id,
                turn_number=len(game["moves"]) + 1,
            )
            npc_responses = None

    if npc_responses is None:
        narration = narrate_move(game, player, action, ruling)
    else:
        narration = narrate_move(game, player, action, ruling, npc_responses=npc_responses)
    ruling["response"] = combine_turn_response(narration, npc_responses)
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        check_move_snapshot(get_game(game_id), game)
        if ruling["consumes_turn"]:
            dice_roll = ruling.get("dice_roll")
            connection.execute(
                "INSERT INTO moves (game_id, turn_number, player, action, referee_explanation, referee_state, "
                "referee_response, dice_roll) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, len(game["moves"]) + 1, player, action, ruling["explanation"], ruling["state"],
                 ruling["response"], json.dumps(dice_roll) if dice_roll else None),
            )
            if ruling["outcome"]:
                connection.execute("UPDATE games SET outcome = ? WHERE id = ?", (ruling["outcome"], game_id))
        if game["pending_roll"]:
            connection.execute("DELETE FROM pending_rolls WHERE game_id = ?", (game_id,))
    return {"game": get_game(game_id), "ruling": ruling}


def status_setup_hash(game):
    setup = [game["created_at"], game["title"], game["rules"], game["players"]]
    return hashlib.sha256(json.dumps(setup).encode()).hexdigest()


def refresh_game_status(game_id):
    from .ai_client import track_game_status

    game = get_game(game_id)
    setup_hash = status_setup_hash(game)
    turn = len(game["moves"])
    connection = get_db()
    saved = connection.execute(
        "SELECT turn_number, items_json FROM game_status WHERE game_id = ? AND setup_hash = ?",
        (game_id, setup_hash),
    ).fetchone()
    through_turn = saved["turn_number"] if saved else None
    if through_turn is not None and through_turn > turn:
        raise Conflict("The game advanced while status was loading. Refresh to see its latest status.")
    report = {"items": json.loads(saved["items_json"]) if saved else [],
              "through_turn": through_turn, "current": through_turn == turn}
    if report["current"] or not os.environ.get("OPENAI_API_KEY"):
        return report

    context = {"title": game["title"], "rules": game["rules"], "players": game["players"],
               "previous_status": report["items"], "previous_turn": through_turn,
               "current_turn": turn, "new_moves": game["moves"][through_turn or 0:]}
    try:
        items = track_game_status(context)
    except (BadGateway, ServiceUnavailable):
        if not saved:
            raise
        return report

    with connection:
        # Moves can still be recorded while the AI is working. Never save a report for a stale turn.
        connection.execute("BEGIN IMMEDIATE")
        current = get_game(game_id)
        if status_setup_hash(current) != setup_hash or len(current["moves"]) != turn:
            raise Conflict("The game changed while its status was updating. Refresh to try again.")
        connection.execute(
            """INSERT INTO game_status (game_id, setup_hash, turn_number, items_json) VALUES (?, ?, ?, ?)
               ON CONFLICT(game_id) DO UPDATE SET setup_hash = excluded.setup_hash,
                   turn_number = excluded.turn_number, items_json = excluded.items_json
               WHERE game_status.setup_hash != excluded.setup_hash OR game_status.turn_number < excluded.turn_number""",
            (game_id, setup_hash, turn, json.dumps(items)),
        )
        persisted = connection.execute("SELECT items_json FROM game_status WHERE game_id = ?", (game_id,)).fetchone()
    return {"items": json.loads(persisted["items_json"]), "through_turn": turn, "current": True}


def read_subgenre(value):
    if not isinstance(value, str) or len(value) > 80:
        raise BadRequest("Subgenre must be text, at most 80 characters.")
    return value.strip()


def validate_idea(data):
    from .ai_client import FIELDS
    if not isinstance(data, dict):
        raise BadRequest("Provide a structured game idea.")
    idea = {field: require_text(data.get(field), field.capitalize(),
                               120 if field == "title" else 1200) for field in FIELDS}
    if data.get("genre"):
        idea["genre"] = require_text(data["genre"], "Genre", 80)
    if subgenre := read_subgenre(data.get("subgenre", "")):
        idea["subgenre"] = subgenre
    return idea


def draft_idea(data):
    from .ai_client import generate_idea
    current = validate_idea(data["idea"]) if data.get("idea") is not None else None
    context = {"genre": require_text(data.get("genre") or (current or {}).get("genre") or "Mystery", "Genre", 80)}
    subgenre = read_subgenre(data.get("subgenre", (current or {}).get("subgenre", "")))
    if subgenre:
        context["subgenre"] = subgenre
    if "timeframe" in data or "location" in data:
        context["timeframe"] = require_text(data.get("timeframe"), "Timeframe", 120)
        context["location"] = require_text(data.get("location"), "Location", 200)
        details = data.get("details", "")
        if not isinstance(details, str) or len(details) > 5000:
            raise BadRequest("Additional details must be text, at most 5000 characters.")
        if details.strip():
            context["additional_details"] = details.strip()
    else:
        context["request"] = require_text(data.get("prompt"), "Game idea or revision", 5000)
    if current is not None:
        context["current_idea"] = current
    for field in ("complexity",):
        value = data.get(field)
        if value:
            context[field] = require_text(value, field, 80)
    idea = {**generate_idea(context), "genre": context["genre"]}
    if subgenre:
        idea["subgenre"] = subgenre
    return public_idea(idea)


def list_ideas():
    return [dict(id=row["id"], idea=public_idea(json.loads(row["definition_json"])))
            for row in get_db().execute("SELECT * FROM ideas ORDER BY id DESC")]


def save_idea(data):
    idea = public_idea(validate_idea(data.get("idea")))
    connection = get_db()
    with connection:
        cursor = connection.execute("INSERT INTO ideas (definition_json) VALUES (?)", (json.dumps(idea),))
    return {"id": cursor.lastrowid, "idea": idea}


def start_instance(idea_id, data):
    connection = get_db()
    row = connection.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    if row is None:
        raise NotFound("Saved idea not found.")
    idea = json.loads(row["definition_json"])
    from .ai_client import FIELDS
    rules = "\n\n".join(f"{field.capitalize()}\n{idea[field]}" for field in FIELDS if field != "title")
    # Both the new session and its source link commit together.
    with connection:
        game = create_game({"title": idea["title"], "rules": rules, "players": data.get("players")},
                           commit=False, genre=public_idea(idea).get("genre"))
        connection.execute("INSERT INTO idea_instances (game_id, idea_id) VALUES (?, ?)", (game["id"], idea_id))
    return game


def replay_game(game_id):
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        original = connection.execute(
            "SELECT g.*, i.idea_id FROM games g LEFT JOIN idea_instances i ON i.game_id = g.id WHERE g.id = ?",
            (game_id,),
        ).fetchone()
        if original is None:
            raise NotFound("Game not found.")
        if not original["outcome"]:
            raise Conflict("The game is still in progress.")
        game = create_game({"title": original["title"], "rules": original["rules"],
                            "players": json.loads(original["players_json"])},
                           commit=False, genre=original["genre"])
        if original["idea_id"] is not None:
            connection.execute("INSERT INTO idea_instances (game_id, idea_id) VALUES (?, ?)",
                               (game["id"], original["idea_id"]))
    return game


def update_idea(idea_id, data):
    idea = validate_idea(data.get("idea"))
    connection = get_db()
    with connection:
        existing = connection.execute("SELECT definition_json FROM ideas WHERE id = ?", (idea_id,)).fetchone()
        if existing is None:
            raise NotFound("Saved idea not found.")
        previous = json.loads(existing["definition_json"])
        if previous.get("genre") and not idea.get("genre"):
            idea["genre"] = previous["genre"]
        if previous.get("subgenre") and "subgenre" not in data["idea"]:
            idea["subgenre"] = previous["subgenre"]
        idea = public_idea(idea)
        if public_idea(previous).get("genre") == "Mystery" and idea.get("genre") == "Mystery":
            idea["ending"] = previous["ending"]
        cursor = connection.execute("UPDATE ideas SET definition_json = ? WHERE id = ?", (json.dumps(idea), idea_id))
        if cursor.rowcount == 0:
            raise NotFound("Saved idea not found.")
    return {"id": idea_id, "idea": public_idea(idea)}


def delete_idea(idea_id):
    connection = get_db()
    with connection:
        connection.execute("DELETE FROM idea_instances WHERE idea_id = ?", (idea_id,))
        cursor = connection.execute("DELETE FROM ideas WHERE id = ?", (idea_id,))
        if cursor.rowcount == 0:
            raise NotFound("Saved idea not found.")


def update_game(game_id, data):
    title = require_text(data.get("title"), "Title", 120)
    rules = require_text(data.get("rules"), "Rules", 10000)
    players = validate_players(data.get("players"))
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        game = get_game(game_id)
        if any(move["player"] not in players for move in game["moves"]):
            raise BadRequest("Keep players who have recorded moves so history remains consistent.")
        if game["active_conversation"] and game["active_conversation"]["player"] not in players:
            raise Conflict("End the active NPC conversation before removing its player.")
        if game["pending_roll"] and (title, rules, players) != (game["title"], game["rules"], game["players"]):
            raise Conflict("Finish the pending dice roll before editing the session.")
        saved_rules = connection.execute("SELECT rules FROM games WHERE id = ?", (game_id,)).fetchone()["rules"]
        original = mystery_rule_parts(saved_rules, game["title"], game["genre"])
        edited = mystery_rule_parts(rules, title, game["genre"])
        if original and edited and edited[1] == MYSTERY_ENDING:
            rules = edited[0] + "\n\nEnding\n" + original[1]
        connection.execute("UPDATE games SET title = ?, rules = ?, players_json = ? WHERE id = ?",
                           (title, rules, json.dumps(players), game_id))
        connection.execute("UPDATE scenes SET turn_number = -1 WHERE game_id = ?", (game_id,))
    return get_game(game_id)


def _require_conversation(game, conversation_id):
    conv = next((item for item in game["conversations"] if item["id"] == conversation_id), None)
    if conv is None:
        raise NotFound("Conversation not found in this session.")
    return conv


_UNKNOWN_LOCATIONS = {"", "unknown", "unspecified", "none", "n/a"}


def _normalize_location(location):
    if not isinstance(location, str):
        return ""
    cleaned = re.sub(r"\s+", " ", location.strip().casefold())
    cleaned = re.sub(r"^(?:in|at|inside|near)\s+", "", cleaned)
    cleaned = re.sub(r"^(?:the|a|an)\s+", "", cleaned)
    return cleaned.strip(" .,!?;:")


def _is_known_location(location):
    return _normalize_location(location) not in _UNKNOWN_LOCATIONS


def _same_location(loc_a, loc_b):
    norm_a = _normalize_location(loc_a)
    norm_b = _normalize_location(loc_b)
    if norm_a in _UNKNOWN_LOCATIONS or norm_b in _UNKNOWN_LOCATIONS:
        return False
    return norm_a == norm_b


def _npc_is_at_player_location(player_loc, npc_loc):
    if not _is_known_location(player_loc) and not _is_known_location(npc_loc):
        return True
    return _same_location(player_loc, npc_loc)


def _normalize_npc_name(name):
    cleaned = re.sub(r"\s+", " ", name.strip().casefold())
    return re.sub(r"^(?:the|a|an)\s+", "", cleaned).strip()


def _find_matching_npc(npc_name, npcs):
    target_exact = npc_name.strip().casefold()
    for npc in npcs:
        if npc["name"].strip().casefold() == target_exact:
            return npc
    target_norm = _normalize_npc_name(npc_name)
    for npc in npcs:
        if _normalize_npc_name(npc["name"]) == target_norm:
            return npc
    return None


def start_conversation(game_id, data):
    player = require_text(data.get("player"), "Player", 80)
    npc_name = require_text(data.get("npc_name"), "NPC name", 100)
    game = get_game(game_id)
    if game["outcome"]:
        raise Conflict("This game is over. Play again to start a new session.")
    if game["pending_roll"]:
        raise Conflict("Finish the pending dice roll before talking to an NPC.")
    if game["active_conversation"]:
        raise Conflict("End the current conversation before starting another.")
    if player not in game["players"]:
        raise BadRequest("Player must belong to this game.")
    if any(p.strip().casefold() == npc_name.casefold() for p in game["players"]):
        raise BadRequest("NPC name must be different from player names.")

    npc_state = refresh_game_npcs(game_id)
    player_loc = npc_state["player_locations"].get(player, "Unknown")
    matched_npc = _find_matching_npc(npc_name, npc_state["npcs"])
    if matched_npc is not None:
        npc_loc = matched_npc.get("location", "Unknown")
        if not _npc_is_at_player_location(player_loc, npc_loc):
            if _is_known_location(npc_loc) and _is_known_location(player_loc):
                raise Conflict(
                    f"{matched_npc['name']} is at {npc_loc}, not {player_loc}. "
                    "Move to the same location to talk to them."
                )
            if _is_known_location(npc_loc):
                raise Conflict(f"{matched_npc['name']} is at {npc_loc}. Move to {npc_loc} to talk to them.")
            raise Conflict(f"{matched_npc['name']} is not at {player_loc}.")
        npc_name = matched_npc["name"]
    elif _is_known_location(player_loc) and npc_state["npcs"]:
        raise Conflict(f"{npc_name} is not at {player_loc}.")

    conv_location = player_loc if _is_known_location(player_loc) else None
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_game(game_id)
        if current["outcome"] or current["pending_roll"] or current["active_conversation"]:
            raise Conflict("The game changed while starting this conversation. Refresh to see its state.")
        cursor = connection.execute(
            "INSERT INTO npc_conversations (game_id, after_turn, player, npc_name, location, status) "
            "VALUES (?, ?, ?, ?, ?, 'active')",
            (game_id, len(current["moves"]), player, npc_name, conv_location),
        )
        conversation_id = cursor.lastrowid
    updated = get_game(game_id)
    return {"conversation": _require_conversation(updated, conversation_id), "game": updated}


def send_conversation_message(game_id, conversation_id, data):
    from .ai_client import generate_npc_conversation_reply_gemini, generate_npc_conversation_reply_openai

    message = require_text(data.get("message"), "Message", 2000)
    game = get_game(game_id)
    if game["outcome"]:
        raise Conflict("This game is over. Play again to start a new session.")
    if game["pending_roll"]:
        raise Conflict("Finish the pending dice roll before continuing this conversation.")
    conversation = _require_conversation(game, conversation_id)
    if conversation["status"] != "active":
        raise Conflict("This conversation has ended. Start a new conversation to talk again.")

    secret_game = referee_game(game)
    try:
        reply = generate_npc_conversation_reply_gemini(secret_game, conversation, message)
    except (BadGateway, ServiceUnavailable) as error:
        record_dev_log(
            "gemini_npc_chat",
            "warning",
            f"Gemini NPC conversation failed ({type(error).__name__}: {error}); falling back to OpenAI.",
            game_id=game_id,
            turn_number=conversation["after_turn"],
        )
        reply = generate_npc_conversation_reply_openai(secret_game, conversation, message)

    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_game(game_id)
        if current["outcome"] or current["pending_roll"] or len(current["moves"]) != len(game["moves"]):
            raise Conflict("The game changed while waiting for the NPC reply.")
        current_conv = _require_conversation(current, conversation_id)
        if current_conv["status"] != "active" or len(current_conv["messages"]) != len(conversation["messages"]):
            raise Conflict("This conversation changed while waiting for the NPC reply.")
        connection.execute(
            "INSERT INTO npc_messages (conversation_id, sender_type, sender_name, content) VALUES (?, 'player', ?, ?)",
            (conversation_id, conversation["player"], message),
        )
        connection.execute(
            "INSERT INTO npc_messages (conversation_id, sender_type, sender_name, content) VALUES (?, 'npc', ?, ?)",
            (conversation_id, conversation["npc_name"], reply),
        )
    updated = get_game(game_id)
    return {
        "conversation": _require_conversation(updated, conversation_id),
        "reply": reply,
        "game": updated,
    }


def end_conversation(game_id, conversation_id):
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        game = get_game(game_id)
        conversation = _require_conversation(game, conversation_id)
        if conversation["status"] == "active":
            connection.execute(
                "UPDATE npc_conversations SET status = 'ended', ended_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE id = ? AND game_id = ?",
                (conversation_id, game_id),
            )
    updated = get_game(game_id)
    return {"conversation": _require_conversation(updated, conversation_id), "game": updated}


def _extract_deterministic_npcs(game):
    players = {p.strip().casefold() for p in game.get("players", [])}
    seen = set()
    found = []

    def add(name, role, location="Unknown"):
        clean = name.strip()
        key = clean.casefold()
        if not clean or len(clean) > 100 or key in players or key in seen:
            return
        seen.add(key)
        found.append({"name": clean, "role": role, "location": location or "Unknown"})

    for conv in reversed(game.get("conversations", [])):
        add(conv["npc_name"], "Spoken with earlier", conv.get("location") or "Unknown")
    for move in game.get("moves", []):
        response = move.get("referee_response") or ""
        for speaker in re.findall(r'^([^:\n"]{1,100}):\s*"', response, flags=re.M):
            add(speaker, f"Encountered on turn {move['turn_number']}", "Unknown")
    return found


def _merge_npcs(primary, extra):
    merged = []
    seen = set()
    for item in [*primary, *extra]:
        key = item["name"].strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append({**item, "location": item.get("location") or "Unknown"})
    return merged[:12]


def _default_player_locations(players, saved_locs=None):
    saved_locs = saved_locs if isinstance(saved_locs, dict) else {}
    return {
        player: (saved_locs.get(player) or "Unknown")
        for player in players
    }


def refresh_game_npcs(game_id):
    from .ai_client import discover_game_npcs

    game = get_game(game_id)
    setup_hash = status_setup_hash(game)
    turn = len(game["moves"])
    deterministic = _extract_deterministic_npcs(game)
    connection = get_db()
    saved = connection.execute(
        "SELECT turn_number, npcs_json FROM game_npcs WHERE game_id = ? AND setup_hash = ?",
        (game_id, setup_hash),
    ).fetchone()
    saved_payload = json.loads(saved["npcs_json"]) if saved else None
    is_location_snapshot = isinstance(saved_payload, dict) and "player_locations" in saved_payload
    through_turn = saved["turn_number"] if (saved and is_location_snapshot) else None
    if through_turn is not None and through_turn > turn:
        raise Conflict("The game advanced while NPCs were loading. Refresh to see the latest NPCs.")
    saved_npcs = saved_payload.get("npcs", []) if is_location_snapshot else (saved_payload or [])
    saved_player_locs = _default_player_locations(
        game["players"],
        saved_payload.get("player_locations") if is_location_snapshot else None,
    )
    report = {
        "player_locations": saved_player_locs,
        "npcs": _merge_npcs(saved_npcs, deterministic),
        "through_turn": through_turn,
        "current": through_turn == turn,
    }
    if report["current"] or not os.environ.get("OPENAI_API_KEY"):
        return report

    previous_state = (
        {"player_locations": saved_player_locs, "npcs": saved_npcs}
        if is_location_snapshot else None
    )
    try:
        discovered = discover_game_npcs(game, previous_state=previous_state)
    except (BadGateway, ServiceUnavailable):
        if not saved and not deterministic:
            return {
                "player_locations": _default_player_locations(game["players"]),
                "npcs": [],
                "through_turn": through_turn,
                "current": False,
            }
        return report

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_game(game_id)
        if status_setup_hash(current) != setup_hash or len(current["moves"]) != turn:
            raise Conflict("The game changed while NPCs were updating. Refresh to try again.")
        connection.execute(
            """INSERT INTO game_npcs (game_id, setup_hash, turn_number, npcs_json) VALUES (?, ?, ?, ?)
               ON CONFLICT(game_id) DO UPDATE SET setup_hash = excluded.setup_hash,
                   turn_number = excluded.turn_number, npcs_json = excluded.npcs_json
               WHERE game_npcs.setup_hash != excluded.setup_hash OR game_npcs.turn_number < excluded.turn_number""",
            (game_id, setup_hash, turn, json.dumps(discovered)),
        )
        persisted = json.loads(
            connection.execute("SELECT npcs_json FROM game_npcs WHERE game_id = ?", (game_id,)).fetchone()["npcs_json"]
        )
    return {
        "player_locations": _default_player_locations(current["players"], persisted.get("player_locations")),
        "npcs": _merge_npcs(persisted.get("npcs", []), _extract_deterministic_npcs(current)),
        "through_turn": turn,
        "current": True,
    }


def delete_game(game_id):
    connection = get_db()
    with connection:
        get_game(game_id)
        connection.execute("DELETE FROM game_npcs WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM npc_conversations WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM scene_turns WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM scene_images WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM scenes WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM moves WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM idea_instances WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM games WHERE id = ?", (game_id,))
