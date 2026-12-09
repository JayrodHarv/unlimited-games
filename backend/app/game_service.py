"""Database operations. Game-specific rule enforcement can be added here."""
import hashlib
import json
import os
import re
import secrets
import threading
from uuid import uuid4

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
    if not isinstance(players, list) or not players:
        raise BadRequest("Provide at least one player in a players array.")
    players = [require_text(player, "Player name", 80) for player in players]
    if len(set(players)) != len(players):
        raise BadRequest("Player names must be unique.")
    return players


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


def finish_move(game, player, action, ruling):
    from .ai_client import narrate_move

    game_id = game["id"]
    ruling = {**ruling, "consumes_turn": ruling["accepted"] and ruling.get("consumes_turn", True)}
    ruling["outcome"] = ruling.get("outcome") if ruling["consumes_turn"] else None
    ruling["response"] = narrate_move(game, player, action, ruling)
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


def delete_game(game_id):
    connection = get_db()
    with connection:
        get_game(game_id)
        connection.execute("DELETE FROM scene_turns WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM scene_images WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM scenes WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM moves WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM idea_instances WHERE game_id = ?", (game_id,))
        connection.execute("DELETE FROM games WHERE id = ?", (game_id,))
