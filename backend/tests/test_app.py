import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
import json
import wave
from urllib.error import URLError

from werkzeug.exceptions import BadGateway

from app.ai_client import FIELDS

from app import create_app
from app.ai_client import build_context


class AppTest(unittest.TestCase):
    def setUp(self):
        # Never read the developer's real .env while testing.
        self.dotenv = patch("app.load_dotenv").start()
        self.addCleanup(patch.stopall)
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "games.db"
        self.app = create_app(self.path)
        self.client = self.app.test_client()
        self.narrator_patch = patch("app.ai_client.narrate_move", return_value="The door opens.")
        self.referee_patch = patch("app.ai_client.referee_move", return_value={
            "accepted": True, "explanation": "Allowed", "state": "Play continues",
        })
        self.narrator = self.narrator_patch.start()
        self.referee = self.referee_patch.start()

    def tearDown(self):
        self.directory.cleanup()

    def test_loads_root_dotenv_without_overriding_environment(self):
        self.dotenv.assert_called_once_with(
            Path(__file__).resolve().parents[2] / ".env", override=False
        )

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key", "OPENAI_TTS_MODEL": "gpt-4o-mini-tts",
                               "OPENAI_TTS_VOICE": "cedar"})
    @patch("app.narration_service.urlopen")
    def test_turn_audio_retries_and_caches_saved_narration(self, speech):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        audio_url = url + "/1/audio"
        self.assertEqual(self.client.post(audio_url).status_code, 404)
        self.client.post(url, json={"player": "Ada", "action": "Open the door"})
        speech.side_effect = URLError("temporarily unavailable")
        self.assertEqual(self.client.post(audio_url).status_code, 502)
        speech.side_effect = None
        speech.return_value.__enter__.return_value.read.return_value = b"\x00\x00" * 240
        result = self.client.post(audio_url)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.mimetype, "audio/wav")
        with wave.open(io.BytesIO(result.data), "rb") as audio:
            self.assertEqual(audio.getframerate(), 24000)
            self.assertEqual(audio.getnframes(), 240)
        payload = json.loads(speech.call_args.args[0].data)
        self.assertEqual(payload["input"], "The door opens.")
        self.assertEqual(payload["model"], "gpt-4o-mini-tts")
        self.assertEqual(payload["voice"], "cedar")
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.post(audio_url).data, result.data)
        self.assertEqual(speech.call_count, 2)
        self.assertEqual(self.client.delete(f"/api/games/{game['id']}").status_code, 200)
        self.assertEqual(self.client.post(audio_url).status_code, 404)

    def create_game(self):
        response = self.client.post("/api/games", json={
            "title": "Test game", "rules": "Take turns.", "players": ["Ada"],
        })
        self.assertEqual(response.status_code, 201)
        return response.json

    def test_persistent_rules_and_ordered_moves(self):
        game = self.create_game()
        for player, action in [("Ada", "Go north"), ("Ada", "Open door")]:
            response = self.client.post(f"/api/games/{game['id']}/moves", json={
                "player": player, "action": action,
            })
            self.assertEqual(response.status_code, 201)
        restarted = create_app(self.path).test_client()
        saved = restarted.get(f"/api/games/{game['id']}").json
        self.assertEqual(saved["rules"], "Take turns.")
        self.assertEqual([m["turn_number"] for m in saved["moves"]], [1, 2])
        self.assertEqual([m["action"] for m in saved["moves"]], ["Go north", "Open door"])
        self.assertEqual(len(build_context(saved)["moves"]), 2)
        self.assertEqual(len(restarted.get("/api/games").json["games"]), 1)

    def test_invalid_moves_do_not_change_history(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        for payload in [{"player": "Unknown", "action": "Move"}, {"player": "Ada", "action": " "}]:
            self.assertEqual(self.client.post(url, json=payload).status_code, 400)
        self.assertEqual(self.client.get(f"/api/games/{game['id']}").json["moves"], [])
        valid = self.client.post(url, json={"player": "Ada", "action": "Move"})
        self.assertEqual(valid.json["game"]["moves"][0]["turn_number"], 1)

    def test_referee_rejection_failure_and_persistence(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        self.referee.return_value = {"accepted": False, "response": "Wait for your turn.", "explanation": "Not your turn", "state": "Unchanged"}
        response = self.client.post(url, json={"player": "Ada", "action": "Move"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["ruling"]["accepted"])
        self.assertEqual(response.json["game"]["moves"], [])
        self.referee.return_value = {"accepted": True, "response": "The door opens.", "explanation": "Allowed", "state": "Ada moved"}
        response = self.client.post(url, json={"player": "Ada", "action": "Move"})
        self.assertEqual(response.status_code, 201)
        saved = create_app(self.path).test_client().get(f"/api/games/{game['id']}").json
        self.assertEqual(saved["moves"][0]["referee_response"], "The door opens.")
        self.assertEqual(saved["moves"][0]["referee_state"], "Ada moved")
        self.assertEqual(saved["moves"][0]["referee_explanation"], "Allowed")

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.urlopen")
    def test_referee_response_validation(self, urlopen):
        self.referee_patch.stop()
        self.narrator_patch.stop()
        provider = MagicMock()
        urlopen.return_value.__enter__.return_value = provider
        ruling = {"accepted": True, "consumes_turn": True, "response": "A door opens.",
                  "explanation": "Allowed", "state": "Door open"}
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        provider.read.side_effect = [json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ruling)}}]}),
                                     json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"response": "A door opens."})}}]})]
        result = self.client.post(url, json={"player": "Ada", "action": "Open door"})
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json["game"]["moves"][0]["referee_response"], "A door opens.")
        provider.read.side_effect = [json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ruling)}}]}),
                                     json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"response": ""})}}]})]
        self.assertEqual(self.client.post(url, json={"player": "Ada", "action": "Enter"}).status_code, 502)
        self.assertEqual(len(self.client.get(f"/api/games/{game['id']}").json["moves"]), 1)

    @patch("app.game_service.secrets.randbelow", side_effect=[2, 16, 4])
    def test_required_dice_roll_persists_before_narration_and_cannot_be_rerolled(self, random_die):
        game = self.create_game()
        base = f"/api/games/{game['id']}"
        move = {"player": "Ada", "action": "Force the door"}
        request = {"dice": [{"count": 2, "sides": 20, "keep": "highest"},
                            {"count": 1, "sides": 6, "keep": "all"}],
                   "modifier": -2, "reason": "Force the door with advantage."}
        self.referee.return_value = {"roll_required": request}
        pending = self.client.post(base + "/moves", json=move)
        self.assertEqual(pending.status_code, 202)
        token = {"token": pending.json["pending_roll"]["token"]}
        self.assertEqual(self.client.post(base + "/moves/resolve", json=token).status_code, 409)
        self.assertEqual(self.client.post(base + "/moves", json=move).status_code, 409)
        self.narrator.assert_not_called()

        rolled = self.client.post(base + "/moves/roll", json=token).json["pending_roll"]["result"]
        self.assertEqual([group["values"] for group in rolled["dice"]], [[3, 17], [5]])
        self.assertEqual(rolled["total"], 20)
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.get(base).json["pending_roll"]["result"], rolled)
        self.assertEqual(restarted.post(base + "/moves/roll", json=token).json["pending_roll"]["result"], rolled)
        self.assertEqual(random_die.call_count, 3)
        self.narrator.assert_not_called()

        self.referee.return_value = {"accepted": True, "explanation": "Passed the check", "state": "Door open"}
        self.narrator.side_effect = BadGateway("Try again")
        self.assertEqual(restarted.post(base + "/moves/resolve", json=token).status_code, 502)
        self.assertEqual(restarted.get(base).json["moves"], [])
        self.narrator.side_effect = None
        resolved = restarted.post(base + "/moves/resolve", json=token)
        self.assertEqual(resolved.status_code, 201)
        expected = {**rolled, "reason": request["reason"]}
        self.assertEqual(self.referee.call_args.args[3], expected)
        self.assertEqual(self.narrator.call_args.args[3]["dice_roll"], expected)
        self.assertEqual(resolved.json["game"]["moves"][0]["dice_roll"], expected)
        self.assertIsNone(resolved.json["game"]["pending_roll"])
        self.assertEqual(restarted.post(base + "/moves/resolve", json=token).status_code, 409)

    def test_rule_and_inventory_questions_leave_the_turn_number_unchanged(self):
        game = self.create_game()
        base = f"/api/games/{game['id']}"
        action = {"player": "Ada", "action": "I open the study door."}
        self.assertEqual(self.client.post(base + "/moves", json=action).json["game"]["moves"][0]["turn_number"], 1)
        self.referee.return_value = {"accepted": True, "consumes_turn": False,
                                     "explanation": "You have a brass key.", "state": "Unchanged"}
        self.narrator.return_value = "You have a brass key."
        for question in ("How does initiative work?", "What items do I have?"):
            response = self.client.post(base + "/moves", json={"player": "Ada", "action": question})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json["ruling"]["accepted"])
            self.assertFalse(response.json["ruling"]["consumes_turn"])
            self.assertEqual([move["turn_number"] for move in response.json["game"]["moves"]], [1])
            self.assertFalse(self.narrator.call_args.args[3]["consumes_turn"])
        self.referee.return_value = {"accepted": True, "consumes_turn": True,
                                     "explanation": "The key fits.", "state": "Unlocked"}
        response = self.client.post(base + "/moves", json={"player": "Ada", "action": "Can I use the brass key to unlock the chest?"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual([move["turn_number"] for move in response.json["game"]["moves"]], [1, 2])

    def test_finished_games_persist_outcome_and_play_again_starts_clean(self):
        for outcome in ("victory", "defeat"):
            with self.subTest(outcome=outcome):
                game = self.create_game()
                base = f"/api/games/{game['id']}"
                action = {"player": "Ada", "action": "Make the final attempt."}
                self.assertEqual(self.client.post(base + "/replay").status_code, 409)
                self.client.post(base + "/notes", json={"text": "A clue from the first session"})
                self.referee.return_value = {"accepted": True, "consumes_turn": False, "outcome": outcome,
                                             "explanation": "Clarification", "state": "Unchanged"}
                clarification = self.client.post(base + "/moves", json={"player": "Ada", "action": "What are the rules?"})
                self.assertIsNone(clarification.json["game"]["outcome"])
                self.referee.return_value = {"accepted": True, "consumes_turn": True, "outcome": outcome,
                                             "explanation": "The game has ended", "state": "Finished"}
                finished = self.client.post(base + "/moves", json=action)
                self.assertEqual(finished.status_code, 201)
                self.assertEqual(finished.json["game"]["outcome"], outcome)
                self.assertEqual(len(finished.json["game"]["moves"]), 1)
                restarted = create_app(self.path).test_client()
                self.assertEqual(restarted.get(base).json["outcome"], outcome)
                self.assertEqual(restarted.post(base + "/moves", json=action).status_code, 409)
                replay = restarted.post(base + "/replay")
                self.assertEqual(replay.status_code, 201)
                self.assertNotEqual(replay.json["id"], game["id"])
                for field in ("title", "rules", "players", "genre"):
                    self.assertEqual(replay.json[field], game[field])
                self.assertIsNone(replay.json["outcome"])
                self.assertEqual(replay.json["moves"], [])
                self.assertEqual(replay.json["notes"], [])
                self.assertIsNone(replay.json["pending_roll"])
                self.assertEqual(restarted.get(base).json["outcome"], outcome)

    def test_stale_referee_result_is_not_saved(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}"
        def edit_during_review(*args):
            other = self.app.test_client()
            other.put(url, json={"title": "Changed", "rules": "New rules", "players": ["Ada"]})
            return {"accepted": True, "response": "The door opens.", "explanation": "Allowed", "state": "Moved"}
        self.referee.side_effect = edit_during_review
        response = self.client.post(url + "/moves", json={"player": "Ada", "action": "Move"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.get(url).json["moves"], [])

    def test_journal_edit_during_refereeing_does_not_cancel_move(self):
        url = f"/api/games/{self.create_game()['id']}"

        def note_during_review(*args):
            response = self.app.test_client().post(url + "/notes", json={"text": "A brass key"})
            self.assertEqual(response.status_code, 201)
            return {"accepted": True, "explanation": "Allowed", "state": "Moved"}

        self.referee.side_effect = note_during_review
        response = self.client.post(url + "/moves", json={"player": "Ada", "action": "Move"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["game"]["notes"][0]["text"], "A brass key")
        self.assertEqual(response.json["game"]["moves"][0]["referee_state"], "Moved")

    @patch.dict("os.environ", {"FAL_KEY": "test-key", "FAL_IMAGE_MODEL": "fal-ai/flux-2-pro"})
    @patch("app.scene_service.scene_has_text", return_value=False)
    @patch("app.scene_service.describe_scene")
    def test_scene_persists_and_reuses_unchanged_image(self, describe, has_text):
        import sys
        game = self.create_game()
        url = f"/api/games/{game['id']}/scene"
        fal = MagicMock()
        fal.subscribe.return_value = {"images": [{"url": "data:image/jpeg;base64,YWJj"}]}
        describe.return_value = {"changed": True, "description": "A detective in a hall"}
        with patch.dict(sys.modules, {"fal_client": fal}):
            has_text.return_value = True
            blocked = self.client.post(url)
            self.assertEqual(blocked.status_code, 502)
            self.assertIn("contained readable text", blocked.json["error"])
            self.assertEqual(self.client.get(url + "s").json["scenes"], [])
            self.assertEqual(fal.subscribe.call_count, 2)
            has_text.side_effect = [True, False]
            fal.subscribe.reset_mock()
            first = self.client.post(url)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(fal.subscribe.call_count, 2)
            self.assertEqual(fal.subscribe.call_args.args[0], "fal-ai/flux-2-pro")
            self.assertNotIn("image_urls", fal.subscribe.call_args.kwargs["arguments"])
            self.assertEqual(first.json["scene"]["description"], "A detective in a hall")
            self.client.post(f"/api/games/{game['id']}/moves", json={"player": "Ada", "action": "Ask a question"})
            describe.return_value = {"changed": False, "description": "Same hall"}
            second = self.client.post(url)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.json["scene"]["image_data"], first.json["scene"]["image_data"])
            self.assertEqual(second.json["scene"]["turn_number"], 1)
            self.assertEqual(fal.subscribe.call_count, 2)
            history = self.client.get(url + "s").json["scenes"]
            self.assertEqual([item["turn_number"] for item in history], [0, 1])
            self.assertEqual(history[0]["image_id"], history[1]["image_id"])
            image = self.client.get(f"/api/games/{game['id']}/scene-images/{history[1]['image_id']}")
            self.assertEqual(image.data, b"abc")
            restarted = create_app(self.path).test_client()
            self.assertEqual(restarted.get(url + "s").json["scenes"], history)
            self.client.post(f"/api/games/{game['id']}/moves", json={"player": "Ada", "action": "Enter the study"})
            describe.return_value = {"changed": True, "description": "A study"}
            has_text.side_effect = None
            has_text.return_value = True
            fallback = self.client.post(url)
            self.assertEqual(fallback.status_code, 200)
            self.assertEqual(fallback.json["scene"]["turn_number"], 2)
            self.assertEqual(fallback.json["scene"]["image_id"], history[1]["image_id"])
            self.assertEqual(fal.subscribe.call_count, 4)
            failed_retry = self.client.post(url, json={"retry": True})
            self.assertEqual(failed_retry.status_code, 502)
            self.assertEqual(self.client.get(url).json["scene"]["image_id"], history[1]["image_id"])
            has_text.return_value = False
            describe.return_value = {"changed": False, "description": "A study"}
            retried = self.client.post(url, json={"retry": True})
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(fal.subscribe.call_args.args[0], "fal-ai/flux-2-pro/edit")
            self.assertEqual(fal.subscribe.call_args.kwargs["arguments"]["image_urls"],
                             [first.json["scene"]["image_data"]])
            updated = self.client.get(url + "s").json["scenes"]
            self.assertEqual(updated[:2], history)
            self.assertEqual(updated[-1]["image_id"], retried.json["scene"]["image_id"])
            self.assertNotEqual(updated[-1]["image_id"], history[1]["image_id"])
            self.assertEqual(self.client.delete(f"/api/games/{game['id']}").status_code, 200)

    @patch.dict("os.environ", {"FAL_KEY": "test-key"})
    @patch("app.scene_service.scene_has_text", return_value=False)
    @patch("app.scene_service.urlopen")
    @patch("app.scene_service.describe_scene")
    def test_history_generates_old_turns_without_future_moves(self, describe, download, has_text):
        import sys
        game = self.create_game()
        move_url = f"/api/games/{game['id']}/moves"
        self.client.post(move_url, json={"player": "Ada", "action": "Open door"})
        self.client.post(move_url, json={"player": "Ada", "action": "Enter"})
        describe.return_value = {"changed": True, "description": "A scene"}
        fal = MagicMock()
        image_url = "https://example.com/scene.jpeg"
        fal.subscribe.return_value = {"images": [{"url": image_url}]}
        response = download.return_value.__enter__.return_value
        response.geturl.return_value = image_url
        response.headers.get_content_type.return_value = "image/jpeg"
        response.read.return_value = b"abc"
        with patch.dict(sys.modules, {"fal_client": fal}):
            scene_url = f"/api/games/{game['id']}/scene"
            self.assertEqual(self.client.post(scene_url, json={"turn": 3}).status_code, 400)
            targeted = self.client.post(scene_url, json={"turn": 2})
            self.assertEqual(targeted.status_code, 200)
            self.assertEqual(targeted.json["scene"]["turn_number"], 2)
            self.assertEqual(len(describe.call_args.args[0]["moves"]), 2)
            cached = self.client.post(scene_url, json={"turn": 2})
            self.assertEqual(cached.json["scene"]["image_id"], targeted.json["scene"]["image_id"])
            self.assertEqual(describe.call_count, 1)
            for turn in range(2):
                self.assertEqual(self.client.post(f"/api/games/{game['id']}/scene").status_code, 200)
                self.assertEqual(len(describe.call_args.args[0]["moves"]), turn)
            history = self.client.get(f"/api/games/{game['id']}/scenes").json["scenes"]
            self.assertEqual([item["turn_number"] for item in history], [0, 1, 2])
            self.assertEqual(len({item["image_id"] for item in history}), 3)
            self.assertEqual(has_text.call_count, 3)
            image = self.client.get(f"/api/games/{game['id']}/scene-images/{history[-1]['image_id']}")
            self.assertEqual(image.data, b"abc")

    @patch.dict("os.environ", {"FAL_KEY": ""})
    def test_missing_image_key_does_not_prevent_moves(self):
        game = self.create_game()
        self.assertEqual(self.client.post(f"/api/games/{game['id']}/scene").status_code, 503)
        self.assertEqual(self.client.post(f"/api/games/{game['id']}/moves", json={"player": "Ada", "action": "Look around"}).status_code, 201)

    def test_journal_persists_and_stays_with_its_session(self):
        first = f"/api/games/{self.create_game()['id']}"
        second = f"/api/games/{self.create_game()['id']}"
        self.assertEqual(self.client.get(first).json["notes"], [])
        for invalid in [" ", "x" * 501]:
            self.assertEqual(self.client.post(first + "/notes", json={"text": invalid}).status_code, 400)
        self.assertEqual(self.client.post("/api/games/999/notes", json={"text": "Clue"}).status_code, 404)

        created = self.client.post(first + "/notes", json={"text": "  A key under the rug.  "})
        self.assertEqual(created.status_code, 201)
        note, = created.json["notes"]
        self.assertEqual(note["text"], "A key under the rug.")
        newer = self.client.post(first + "/notes", json={"text": "The back door was unlocked."})
        self.assertEqual(newer.json["notes"][1], note)

        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.get(first).json["notes"], newer.json["notes"])
        self.assertEqual(restarted.get(second).json["notes"], [])
        self.assertEqual(restarted.delete(f"{second}/notes/{note['id']}").status_code, 404)
        removed = restarted.delete(f"{first}/notes/{note['id']}")
        self.assertEqual(removed.json["notes"], newer.json["notes"][:1])
        self.assertEqual(restarted.delete(first).status_code, 200)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_notes").fetchone()[0], 0)

    def test_existing_database_gets_a_journal_without_losing_moves(self):
        url = f"/api/games/{self.create_game()['id']}"
        self.client.post(url + "/moves", json={"player": "Ada", "action": "Open the door"})
        # Simulate a database from before the journal table existed.
        with sqlite3.connect(self.path) as connection:
            connection.execute("DROP TABLE game_notes")
        upgraded = create_app(self.path).test_client()
        game = upgraded.get(url).json
        self.assertEqual(game["moves"][0]["action"], "Open the door")
        self.assertEqual(game["notes"], [])
        self.assertEqual(upgraded.post(url + "/notes", json={"text": "A broken lock"}).status_code, 201)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.track_game_status")
    def test_status_starts_cached_updates_after_moves_and_survives_failure(self, track):
        game = self.create_game()
        url = f"/api/games/{game['id']}"
        starting = [{"label": "Turns left", "value": "5"}]
        track.return_value = starting
        result = self.client.post(url + "/status")
        self.assertEqual(result.json, {"items": starting, "through_turn": 0, "current": True})
        self.assertEqual(track.call_args.args[0]["new_moves"], [])
        self.client.post(url + "/notes", json={"text": "Private player notes"})
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.post(url + "/status").json, result.json)
        self.assertEqual(track.call_count, 1)

        move = {"player": "Ada", "action": "Open the door"}
        self.referee.return_value = {"accepted": False, "explanation": "Locked", "state": "Play continues"}
        self.assertEqual(restarted.post(url + "/moves", json=move).status_code, 200)
        self.assertEqual(restarted.post(url + "/status").json, result.json)
        self.assertEqual(track.call_count, 1)
        self.referee.return_value = {"accepted": True, "explanation": "Unlocked", "state": "Four turns left"}
        self.assertEqual(restarted.post(url + "/moves", json=move).status_code, 201)
        track.side_effect = BadGateway()
        self.assertEqual(restarted.post(url + "/status").json,
                         {"items": starting, "through_turn": 0, "current": False})
        context = track.call_args.args[0]
        self.assertNotIn("notes", context)
        self.assertEqual(context["previous_status"], starting)
        self.assertEqual(context["previous_turn"], 0)
        self.assertEqual([move["action"] for move in context["new_moves"]], ["Open the door"])
        self.assertEqual(context["new_moves"][0]["referee_state"], "Four turns left")

        track.side_effect = None
        track.return_value = [{"label": "Turns left", "value": "4"}]
        self.assertEqual(restarted.post(url + "/status").json,
                         {"items": track.return_value, "through_turn": 1, "current": True})
        self.assertEqual(restarted.delete(url).status_code, 200)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_status").fetchone()[0], 0)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.urlopen")
    def test_status_provider_accepts_empty_and_rejects_unsupported_quotes(self, urlopen):
        rules = "The investigation lasts five turns."
        game = self.client.post("/api/games", json={"title": "Mystery", "rules": rules, "players": ["Ada"]}).json
        url = f"/api/games/{game['id']}"
        response = MagicMock()
        urlopen.return_value.__enter__.return_value = response

        def provider_returns(items):
            response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"items": items}),
            }}]})

        provider_returns([{"label": "Health", "value": "100", "rule": "Start with 100 health."}])
        self.assertEqual(self.client.post(url + "/status").status_code, 502)
        provider_returns([{"label": "Turns left", "value": "5", "rule": rules}])
        self.assertEqual(self.client.post(url + "/status").json["items"], [{"label": "Turns left", "value": "5"}])

        self.client.put(url, json={"title": game["title"], "rules": "Take turns.", "players": ["Ada"]})
        provider_returns([])
        self.assertEqual(self.client.post(url + "/status").json,
                         {"items": [], "through_turn": 0, "current": True})

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.track_game_status")
    def test_status_does_not_save_report_after_game_advances(self, track):
        url = f"/api/games/{self.create_game()['id']}"

        def make_move(_context):
            separate_app = create_app(self.path).test_client()
            self.assertEqual(separate_app.post(url + "/moves", json={"player": "Ada", "action": "Move"}).status_code, 201)
            return [{"label": "Turns left", "value": "2"}]

        track.side_effect = make_move
        self.assertEqual(self.client.post(url + "/status").status_code, 409)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_status").fetchone()[0], 0)

    def test_validation_and_missing_game(self):
        for payload in [[], {}, {"title": "X", "rules": "Y", "players": ["Ada", "Lin"]},
                        {"title": "X", "rules": "Y", "players": ["Ada", " Ada "]}]:
            self.assertEqual(self.client.post("/api/games", json=payload).status_code, 400)
        self.assertEqual(self.client.get("/api/games/999").status_code, 404)
        self.assertEqual(self.client.post("/api/games/999/moves", json={"player": "Ada", "action": "Move"}).status_code, 404)

    def idea(self):
        return {field: f"Example {field}" for field in FIELDS}

    @patch("app.ai_client.generate_idea")
    def test_generation_revision_and_approval(self, generate):
        generate.return_value = self.idea()
        response = self.client.post("/api/ideas/draft", json={"prompt": "A space mystery", "genre": "Mystery"})
        self.assertEqual(response.status_code, 200)
        original = response.json["idea"]
        self.assertEqual(self.client.get("/api/ideas").json["ideas"], [])
        revised = {**original, "objective": "Cooperate to escape"}
        generate.return_value = revised
        response = self.client.post("/api/ideas/draft", json={"prompt": "Make it cooperative", "idea": original})
        self.assertEqual(response.json["idea"], revised)
        self.assertEqual(generate.call_args.args[0]["current_idea"], original)
        self.assertEqual(generate.call_args.args[0]["request"], "Make it cooperative")
        self.assertEqual(generate.call_args.args[0]["genre"], "Mystery")
        self.client.post("/api/ideas/draft", json={"prompt": "A game", "genre": "Strategy"})
        self.assertEqual(generate.call_args.args[0]["genre"], "Strategy")
        saved = self.client.post("/api/ideas", json={"idea": revised})
        self.assertEqual(saved.status_code, 201)
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.get("/api/ideas").json["ideas"][0]["idea"], revised)

    @patch("app.ai_client.generate_idea")
    def test_mystery_setting_fields(self, generate):
        generate.return_value = self.idea()
        url = "/api/ideas/draft"
        response = self.client.post(url, json={"timeframe": " 1920s ", "location": " Chicago ",
                                               "details": " A winter storm ", "complexity": "Simple"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(generate.call_args.args[0], {"genre": "Mystery", "timeframe": "1920s",
                         "location": "Chicago", "additional_details": "A winter storm", "complexity": "Simple"})
        response = self.client.post(url, json={"timeframe": "Present", "location": "London", "details": " "})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("additional_details", generate.call_args.args[0])
        adventure = self.client.post(url, json={"genre": "Adventure", "subgenre": " Space opera ",
                                                "timeframe": "Far future", "location": "Europa",
                                                "details": "A missing expedition"})
        self.assertEqual(adventure.status_code, 200)
        self.assertEqual(generate.call_args.args[0], {"genre": "Adventure", "subgenre": "Space opera",
                         "timeframe": "Far future", "location": "Europa",
                         "additional_details": "A missing expedition"})
        revised = self.client.post(url, json={"prompt": "Add two rivals", "idea": adventure.json["idea"]})
        self.assertEqual(revised.json["idea"]["subgenre"], "Space opera")
        self.assertEqual(generate.call_args.args[0]["subgenre"], "Space opera")
        self.assertEqual(self.client.post("/api/ideas", json={"idea": revised.json["idea"]})
                         .json["idea"]["subgenre"], "Space opera")
        for body in ({"timeframe": "", "location": "London"}, {"timeframe": "Present"},
                     {"timeframe": "Present", "location": "London", "details": []}):
            self.assertEqual(self.client.post(url, json=body).status_code, 400)

    @patch("app.ai_client.generate_idea")
    def test_mystery_endings_are_public_procedure_and_legacy_solution_stays_private(self, generate):
        secret = "The culprit was Rowan, who poisoned the tea to inherit the estate."
        idea = {**self.idea(), "premise": "Investigate a murder at the estate.", "ending": secret}
        generate.return_value = idea
        draft = self.client.post("/api/ideas/draft", json={"genre": "Mystery", "prompt": "An estate mystery"})
        self.assertEqual(draft.status_code, 200)
        self.assertIn("final accusation", draft.json["idea"]["ending"])
        self.assertNotIn(secret, draft.get_data(as_text=True))
        saved = self.client.post("/api/ideas", json={"idea": {**idea, "genre": "Mystery"}})
        self.assertNotIn(secret, saved.get_data(as_text=True))
        adventure = self.client.post("/api/ideas", json={"idea": {**idea, "genre": "Adventure"}})
        self.assertEqual(adventure.json["idea"]["ending"], secret)

        with sqlite3.connect(self.path) as connection:
            legacy_id = connection.execute("INSERT INTO ideas (definition_json) VALUES (?)",
                                           (json.dumps(idea),)).lastrowid
        legacy_idea = next(item["idea"] for item in self.client.get("/api/ideas").json["ideas"]
                           if item["id"] == legacy_id)
        self.assertEqual(legacy_idea["ending"], draft.json["idea"]["ending"])
        game = self.client.post(f"/api/ideas/{legacy_id}/instances", json={"players": ["Ada"]}).json
        game_url = f"/api/games/{game['id']}"
        self.assertIn("final accusation", game["rules"])
        self.assertNotIn(secret, game["rules"])
        self.assertNotIn(secret, self.client.get(game_url).get_data(as_text=True))
        self.assertNotIn(secret, self.client.get("/api/games").get_data(as_text=True))
        result = self.client.post(game_url + "/moves", json={"player": "Ada", "action": "Investigate the study"})
        self.assertEqual(result.status_code, 201)
        self.assertEqual(self.referee.call_args.args[0]["private_solution"], secret)
        self.assertNotIn("private_solution", self.narrator.call_args.args[0])
        self.assertNotIn(secret, result.get_data(as_text=True))

    def test_independent_instances_and_invalid_players(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        url = f"/api/ideas/{saved['id']}/instances"
        self.assertEqual(self.client.post(url, json={"players": ["Ada", "Ada"]}).status_code, 400)
        self.assertEqual(self.client.get("/api/games").json["games"], [])
        first = self.client.post(url, json={"players": ["Ada"]}).json
        second = self.client.post(url, json={"players": ["Lin"]}).json
        self.assertNotEqual(first["id"], second["id"])
        self.client.post(f"/api/games/{first['id']}/moves", json={"player": "Ada", "action": "Explore"})
        self.assertEqual(self.client.get(f"/api/games/{second['id']}").json["moves"], [])
        self.assertIn(self.idea()["setup"], first["rules"])
        self.assertEqual(self.client.post("/api/ideas/999/instances", json={"players": ["Ada"]}).status_code, 404)

    def test_idea_validation_and_missing_configuration(self):
        for payload in [{}, {"prompt": " "}, {"prompt": "x", "idea": []}]:
            self.assertEqual(self.client.post("/api/ideas/draft", json=payload).status_code, 400)
        self.assertEqual(self.client.post("/api/ideas", json={"idea": {}}).status_code, 400)
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 503)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.urlopen")
    def test_ai_adapter_validates_provider_output(self, urlopen):
        response = MagicMock()
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.idea())}}]})
        urlopen.return_value.__enter__.return_value = response
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 200)
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 502)
        urlopen.side_effect = TimeoutError()
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 502)

    def test_edit_idea_preserves_sessions_and_delete_keeps_them(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        url = f"/api/ideas/{saved['id']}"
        original = self.client.post(url + "/instances", json={"players": ["Ada"]}).json
        updated = {**self.idea(), "title": "Revised title", "rules": "New rules"}
        self.assertEqual(self.client.put(url, json={"idea": updated}).status_code, 200)
        self.assertEqual(self.client.get(f"/api/games/{original['id']}").json["rules"], original["rules"])
        new = self.client.post(url + "/instances", json={"players": ["Lin"]}).json
        self.assertEqual(new["title"], "Revised title")
        self.assertIn("New rules", new["rules"])
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.get("/api/ideas").json["ideas"], [])
        self.assertEqual(self.client.get(f"/api/games/{original['id']}").status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_edit_and_delete_session_preserves_history_and_idea(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        self.assertEqual(
            self.client.post(f"/api/ideas/{saved['id']}/instances", json={"players": ["Ada", "Lin"]}).status_code,
            400,
        )
        game = self.client.post(f"/api/ideas/{saved['id']}/instances", json={"players": ["Ada"]}).json
        url = f"/api/games/{game['id']}"
        self.client.post(url + "/moves", json={"player": "Ada", "action": "Explore"})
        changes = {"title": "Renamed session", "rules": "Updated rules", "players": ["Ada"]}
        response = self.client.put(url, json=changes)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["title"], changes["title"])
        self.assertEqual(response.json["moves"][0]["action"], "Explore")
        for players in [["Sam"], ["Ada", "Sam"], ["Ada", "Ada"], []]:
            self.assertEqual(self.client.put(url, json={**changes, "players": players}).status_code, 400)
        self.assertEqual(self.client.get(url).json["players"], ["Ada"])
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(len(self.client.get("/api/ideas").json["ideas"]), 1)
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_management_validation_and_missing_records(self):
        self.assertEqual(self.client.put("/api/ideas/999", json={"idea": self.idea()}).status_code, 404)
        self.assertEqual(self.client.put("/api/ideas/999", json={"idea": {}}).status_code, 400)
        self.assertEqual(self.client.put("/api/games/999", json={"title": "X", "rules": "Y", "players": ["Ada"]}).status_code, 404)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key", "OPENAI_REASONING_EFFORT": "high"})
    @patch("app.ai_client.urlopen")
    def test_reasoning_effort_configuration(self, urlopen):
        response = MagicMock()
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.idea())}}]})
        urlopen.return_value.__enter__.return_value = response
        for effort in ["high", ""]:
            with patch.dict("os.environ", {"OPENAI_REASONING_EFFORT": effort}):
                self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 200)
                payload = json.loads(urlopen.call_args.args[0].data)
                if effort:
                    self.assertEqual(payload["reasoning_effort"], effort)
                else:
                    self.assertNotIn("reasoning_effort", payload)
        urlopen.reset_mock()
        with patch.dict("os.environ", {"OPENAI_REASONING_EFFORT": "invalid"}):
            self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 503)
            urlopen.assert_not_called()

    def test_gemini_npc_responses_combine_with_narrator_and_receive_private_solution(self):
        secret = "The culprit was Rowan, who poisoned the tea to inherit the estate."
        idea = {**self.idea(), "premise": "Investigate a murder at the estate.", "ending": secret}
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            with connection:
                legacy_id = connection.execute(
                    "INSERT INTO ideas (definition_json) VALUES (?)",
                    (json.dumps(idea),),
                ).lastrowid
        game = self.client.post(f"/api/ideas/{legacy_id}/instances", json={"players": ["Ada"]}).json
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.models.generate_content.return_value = MagicMock(
            text=json.dumps({"npcs": [{"speaker": "Caretaker", "dialogue": '"I never touched the tea."'}]})
        )
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key", "GEMINI_MODEL": "gemini-2.5-flash"}):
            with patch("google.genai.Client", return_value=mock_client) as client_cls:
                response = self.client.post(f"/api/games/{game['id']}/moves",
                                            json={"player": "Ada", "action": "Question the caretaker"})
        self.assertEqual(response.status_code, 201)
        client_cls.assert_called_once_with(api_key="test-gemini-key")
        gen_kwargs = mock_client.models.generate_content.call_args.kwargs
        self.assertEqual(gen_kwargs["model"], "gemini-2.5-flash")
        gemini_payload = json.loads(gen_kwargs["contents"])
        self.assertEqual(gemini_payload["private_solution"], secret)
        self.assertNotIn("private_solution", self.narrator.call_args.args[0])
        self.assertEqual(
            self.narrator.call_args.kwargs["npc_responses"],
            [{"speaker": "Caretaker", "dialogue": "I never touched the tea."}],
        )
        expected_text = 'The door opens.\n\nCaretaker: "I never touched the tea."'
        self.assertEqual(response.json["ruling"]["response"], expected_text)
        self.assertEqual(response.json["game"]["moves"][0]["referee_response"], expected_text)
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dev_logs").fetchone()[0], 0)

    def test_gemini_npc_skipped_on_rejected_and_clarification_moves(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key"}):
            with patch("google.genai.Client") as client_cls:
                self.referee.return_value = {"accepted": False, "explanation": "Locked", "state": "Unchanged"}
                rejected = self.client.post(url, json={"player": "Ada", "action": "Walk through wall"})
                self.assertEqual(rejected.status_code, 200)
                self.referee.return_value = {
                    "accepted": True, "consumes_turn": False,
                    "explanation": "You have a key.", "state": "Unchanged",
                }
                clarification = self.client.post(url, json={"player": "Ada", "action": "What do I carry?"})
                self.assertEqual(clarification.status_code, 200)
        client_cls.assert_not_called()
        self.assertNotIn("npc_responses", self.narrator.call_args.kwargs)
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dev_logs").fetchone()[0], 0)

    def test_gemini_npc_failure_logs_to_dev_logs_and_falls_back_to_narrator_only(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.models.generate_content.side_effect = RuntimeError("Gemini outage")
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key"}):
            with patch("google.genai.Client", return_value=mock_client):
                with self.assertLogs(self.app.logger, level="WARNING") as logs:
                    first = self.client.post(url, json={"player": "Ada", "action": "Talk to guard"})
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json["ruling"]["response"], "The door opens.")
        self.assertNotIn("npc_responses", self.narrator.call_args.kwargs)
        self.assertTrue(any("Gemini NPC call failed" in line for line in logs.output))

        # Placeholder/missing key also falls back cleanly and records a dev_log entry.
        with patch.dict("os.environ", {"GEMINI_API_KEY": "your_gemini_api_key_here"}):
            second = self.client.post(url, json={"player": "Ada", "action": "Ask merchant"})
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.json["ruling"]["response"], "The door opens.")

        # Invalid Gemini NPC output (e.g. speaking as a player character) also falls back and logs.
        mock_client.models.generate_content.side_effect = None
        mock_client.models.generate_content.return_value = MagicMock(
            text=json.dumps({"npcs": [{"speaker": "Ada", "dialogue": "I am a player!"}]})
        )
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key"}):
            with patch("google.genai.Client", return_value=mock_client):
                third = self.client.post(url, json={"player": "Ada", "action": "Check hallway"})
        self.assertEqual(third.status_code, 201)
        self.assertEqual(third.json["ruling"]["response"], "The door opens.")
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            rows = connection.execute(
                "SELECT game_id, turn_number, source, level, message FROM dev_logs ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][:4], (game["id"], 1, "gemini_npc", "WARNING"))
        self.assertIn("Gemini outage", rows[0][4])
        self.assertEqual(rows[1][:4], (game["id"], 2, "gemini_npc", "WARNING"))
        self.assertIn("GEMINI_API_KEY", rows[1][4])
        self.assertEqual(rows[2][:4], (game["id"], 3, "gemini_npc", "WARNING"))
        self.assertIn("invalid NPC speaker", rows[2][4])

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key", "GEMINI_API_KEY": "test-gemini-key"})
    @patch("app.ai_client.urlopen")
    def test_gemini_npc_prompt_passed_to_narrator_without_npc_speech_permission(self, urlopen):
        self.narrator_patch.stop()
        game = self.create_game()
        provider = MagicMock()
        urlopen.return_value.__enter__.return_value = provider
        provider.read.return_value = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"response": "Rain patters outside."})}}]
        })
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.models.generate_content.return_value = MagicMock(
            text=json.dumps({"npcs": []})
        )
        with patch("google.genai.Client", return_value=mock_client):
            result = self.client.post(f"/api/games/{game['id']}/moves", json={"player": "Ada", "action": "Listen"})
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json["ruling"]["response"], "Rain patters outside.")
        narrator_payload = json.loads(urlopen.call_args.args[0].data)
        self.assertIn("no NPCs speak this turn", narrator_payload["messages"][0]["content"])

    def test_between_turn_npc_conversations_persist_and_feed_future_turns(self):
        secret = "The culprit was Rowan, who poisoned the tea."
        idea = {**self.idea(), "premise": "Investigate a murder at the estate.", "ending": secret}
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            with connection:
                legacy_id = connection.execute(
                    "INSERT INTO ideas (definition_json) VALUES (?)",
                    (json.dumps(idea),),
                ).lastrowid
        game = self.client.post(f"/api/ideas/{legacy_id}/instances", json={"players": ["Ada"]}).json
        base = f"/api/games/{game['id']}"

        # Turn 1
        self.assertEqual(self.client.post(base + "/moves", json={"player": "Ada", "action": "Enter the foyer"}).status_code, 201)

        # Start conversation with Caretaker between turn 1 and turn 2
        started = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Caretaker"})
        self.assertEqual(started.status_code, 201)
        conv_id = started.json["conversation"]["id"]
        self.assertEqual(started.json["conversation"]["after_turn"], 1)
        self.assertEqual(started.json["conversation"]["status"], "active")
        self.assertIsNotNone(started.json["game"]["active_conversation"])

        # Cannot start another conversation or submit a move while one is active
        self.assertEqual(
            self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Butler"}).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(base + "/moves", json={"player": "Ada", "action": "Search kitchen"}).status_code,
            409,
        )

        # Back-and-forth interrogation via Gemini
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.models.generate_content.side_effect = [
            MagicMock(text=json.dumps({"dialogue": '"I was locking the greenhouse at midnight."'})),
            MagicMock(text=json.dumps({"dialogue": "Nobody else had the spare key."})),
        ]
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key", "GEMINI_MODEL": "gemini-2.5-flash"}):
            with patch("google.genai.Client", return_value=mock_client):
                first_msg = self.client.post(
                    f"{base}/conversations/{conv_id}/messages",
                    json={"message": "Where were you at midnight?"},
                )
                self.assertEqual(first_msg.status_code, 201)
                self.assertEqual(first_msg.json["reply"], "I was locking the greenhouse at midnight.")
                second_msg = self.client.post(
                    f"{base}/conversations/{conv_id}/messages",
                    json={"message": "Who else had a key?"},
                )
                self.assertEqual(second_msg.status_code, 201)
                self.assertEqual(second_msg.json["reply"], "Nobody else had the spare key.")

        # Second Gemini call received private_solution and first exchange in conversation history
        second_payload = json.loads(mock_client.models.generate_content.call_args.kwargs["contents"])
        self.assertEqual(second_payload["private_solution"], secret)
        self.assertEqual(len(second_payload["conversation"]["messages"]), 2)
        self.assertEqual(second_payload["player_message"], "Who else had a key?")
        # Turns did not advance
        self.assertEqual(len(second_msg.json["game"]["moves"]), 1)

        # End conversation
        ended = self.client.post(f"{base}/conversations/{conv_id}/end", json={})
        self.assertEqual(ended.status_code, 200)
        self.assertEqual(ended.json["conversation"]["status"], "ended")
        self.assertIsNotNone(ended.json["conversation"]["ended_at"])
        self.assertIsNone(ended.json["game"]["active_conversation"])

        # Cannot send messages after ending
        self.assertEqual(
            self.client.post(f"{base}/conversations/{conv_id}/messages", json={"message": "One more thing"}).status_code,
            409,
        )

        # Talk to a different NPC before taking Turn 2
        other = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Lady Eleanor"})
        self.assertEqual(other.status_code, 201)
        other_id = other.json["conversation"]["id"]
        mock_client.models.generate_content.side_effect = [
            MagicMock(text=json.dumps({"dialogue": "I saw Rowan near the study."})),
        ]
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gemini-key"}):
            with patch("google.genai.Client", return_value=mock_client):
                self.assertEqual(
                    self.client.post(
                        f"{base}/conversations/{other_id}/messages",
                        json={"message": "Did you see anyone near the study?"},
                    ).status_code,
                    201,
                )
        self.assertEqual(self.client.post(f"{base}/conversations/{other_id}/end", json={}).status_code, 200)

        # Persistence across restart
        restarted = create_app(self.path).test_client()
        persisted = restarted.get(base).json
        self.assertEqual(len(persisted["conversations"]), 2)
        self.assertEqual(len(persisted["conversations"][0]["messages"]), 4)
        self.assertEqual(len(persisted["conversations"][1]["messages"]), 2)

        # Turn 2 passes both conversations into referee context
        turn2 = restarted.post(base + "/moves", json={"player": "Ada", "action": "Inspect the greenhouse"})
        self.assertEqual(turn2.status_code, 201)
        self.assertEqual(len(turn2.json["game"]["moves"]), 2)
        referee_game_arg = self.referee.call_args.args[0]
        self.assertEqual(len(referee_game_arg["conversations"]), 2)
        self.assertEqual(referee_game_arg["conversations"][0]["npc_name"], "Caretaker")

    @patch("app.ai_client.urlopen")
    def test_npc_conversation_falls_back_to_openai_and_handles_missing_keys(self, urlopen):
        game = self.create_game()
        base = f"/api/games/{game['id']}"
        conv = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Guard"}).json["conversation"]
        msg_url = f"{base}/conversations/{conv['id']}/messages"

        # Neither Gemini nor OpenAI configured -> 503 and no orphan message persisted
        with patch.dict("os.environ", {"GEMINI_API_KEY": "", "OPENAI_API_KEY": ""}):
            with self.assertLogs(self.app.logger, level="WARNING"):
                missing = self.client.post(msg_url, json={"message": "Who goes there?"})
        self.assertEqual(missing.status_code, 503)
        self.assertEqual(self.client.get(base).json["active_conversation"]["messages"], [])

        # Missing Gemini key falls back to OpenAI and logs to dev_logs
        provider = MagicMock()
        urlopen.return_value.__enter__.return_value = provider
        provider.read.return_value = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"dialogue": "Halt, traveler."})}}]
        })
        with patch.dict("os.environ", {"GEMINI_API_KEY": "your_gemini_api_key_here", "OPENAI_API_KEY": "test-key"}):
            with self.assertLogs(self.app.logger, level="WARNING"):
                fallback = self.client.post(msg_url, json={"message": "What are you guarding?"})
        self.assertEqual(fallback.status_code, 201)
        self.assertEqual(fallback.json["reply"], "Halt, traveler.")
        self.assertEqual(len(fallback.json["conversation"]["messages"]), 2)
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            logs = connection.execute("SELECT source, level FROM dev_logs ORDER BY id").fetchall()
        self.assertEqual(logs[-1], ("gemini_npc_chat", "WARNING"))

    def test_npc_conversation_validation_and_cascade_delete(self):
        game = self.create_game()
        base = f"/api/games/{game['id']}"
        self.assertEqual(self.client.post(base + "/conversations", json={"player": "Unknown", "npc_name": "Guard"}).status_code, 400)
        self.assertEqual(self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "ada"}).status_code, 400)
        self.assertEqual(self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": " "}).status_code, 400)
        self.assertEqual(self.client.post("/api/games/999/conversations", json={"player": "Ada", "npc_name": "Guard"}).status_code, 404)

        conv = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Guard"}).json["conversation"]
        self.assertEqual(self.client.post(f"{base}/conversations/{conv['id']}/messages", json={"message": " "}).status_code, 400)
        self.assertEqual(self.client.post(f"{base}/conversations/999/end", json={}).status_code, 404)
        self.assertEqual(self.client.post(f"{base}/conversations/{conv['id']}/end", json={}).status_code, 200)

        self.assertEqual(self.client.delete(base).status_code, 200)
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM npc_conversations").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM npc_messages").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_npcs").fetchone()[0], 0)

    @patch("app.ai_client.urlopen")
    def test_npc_discovery_caches_and_extracts_speakers_without_leaking_solution(self, urlopen):
        secret = "Secret culprit is Butler."
        idea = {**self.idea(), "premise": "A murder mystery.", "ending": secret}
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            with connection:
                legacy_id = connection.execute(
                    "INSERT INTO ideas (definition_json) VALUES (?)",
                    (json.dumps(idea),),
                ).lastrowid
        game = self.client.post(f"/api/ideas/{legacy_id}/instances", json={"players": ["Ada"]}).json
        base = f"/api/games/{game['id']}"

        # Deterministic extraction from spoken NPC turn even without OPENAI_API_KEY
        self.narrator.return_value = 'The door opens.\n\nCaretaker: "Who is there?"'
        self.assertEqual(self.client.post(base + "/moves", json={"player": "Ada", "action": "Knock"}).status_code, 201)
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            offline = self.client.post(base + "/npcs", json={})
        self.assertEqual(offline.status_code, 200)
        self.assertEqual([n["name"] for n in offline.json["npcs"]], ["Caretaker"])

        # AI discovery runs once per turn, excludes private_solution, and caches result
        provider = MagicMock()
        urlopen.return_value.__enter__.return_value = provider
        provider.read.return_value = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                "player_locations": {"Ada": "Foyer"},
                "npcs": [
                    {"name": "Lady Eleanor", "role": "Estate owner", "location": "Foyer"},
                    {"name": "Ada", "role": "Player", "location": "Foyer"},
                ],
            })}}]
        })
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}):
            discovered = self.client.post(base + "/npcs", json={})
            cached = self.client.post(base + "/npcs", json={})
        self.assertEqual(discovered.status_code, 200)
        self.assertEqual(urlopen.call_count, 1)
        payload = json.loads(urlopen.call_args.args[0].data)["messages"][1]["content"]
        self.assertNotIn(secret, payload)
        self.assertEqual(discovered.json["player_locations"], {"Ada": "Foyer"})
        names = [npc["name"] for npc in discovered.json["npcs"]]
        self.assertEqual(names, ["Lady Eleanor", "Caretaker"])
        self.assertEqual(discovered.json["npcs"][0]["location"], "Foyer")
        self.assertEqual(cached.json["npcs"], discovered.json["npcs"])

    @patch("app.ai_client.urlopen")
    def test_npc_conversations_require_same_location_and_track_movement(self, urlopen):
        game = self.create_game()
        base = f"/api/games/{game['id']}"
        provider = MagicMock()
        urlopen.return_value.__enter__.return_value = provider

        def set_locations(player_locs, npcs):
            provider.read.return_value = json.dumps({
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                    "player_locations": player_locs,
                    "npcs": npcs,
                })}}]
            })

        set_locations(
            {"Ada": "the Foyer"},
            [
                {"name": "Lady Eleanor", "role": "Host", "location": "Foyer"},
                {"name": "Caretaker", "role": "Groundskeeper", "location": "Greenhouse"},
                {"name": "Butler", "role": "Staff", "location": "Kitchen"},
            ],
        )
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}):
            state0 = self.client.post(base + "/npcs", json={}).json
            self.assertEqual(state0["player_locations"], {"Ada": "the Foyer"})

            # Ada in Foyer cannot talk to Caretaker (Greenhouse), Butler (Kitchen), or unknown NPC
            blocked = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Caretaker"})
            self.assertEqual(blocked.status_code, 409)
            self.assertIn("Greenhouse", blocked.json["error"])
            self.assertEqual(
                self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Butler"}).status_code,
                409,
            )
            self.assertEqual(
                self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Stranger"}).status_code,
                409,
            )

            # Ada CAN talk to Lady Eleanor (normalized "the Foyer" == "Foyer")
            eleanor = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "the Lady Eleanor"})
            self.assertEqual(eleanor.status_code, 201)
            self.assertEqual(eleanor.json["conversation"]["npc_name"], "Lady Eleanor")
            self.assertEqual(eleanor.json["conversation"]["location"], "the Foyer")
            self.assertEqual(
                self.client.post(f"{base}/conversations/{eleanor.json['conversation']['id']}/end", json={}).status_code,
                200,
            )

            # Ada moves to the Greenhouse on Turn 1
            self.assertEqual(
                self.client.post(base + "/moves", json={"player": "Ada", "action": "Walk to the greenhouse"}).status_code,
                201,
            )
            set_locations(
                {"Ada": "Greenhouse"},
                [
                    {"name": "Lady Eleanor", "role": "Host", "location": "Foyer"},
                    {"name": "Caretaker", "role": "Groundskeeper", "location": "Greenhouse"},
                    {"name": "Butler", "role": "Staff", "location": "Kitchen"},
                ],
            )
            # Calling /conversations automatically refreshes stale turn-1 locations and passes previous_locations
            caretaker = self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Caretaker"})
            self.assertEqual(caretaker.status_code, 201)
            self.assertEqual(caretaker.json["conversation"]["location"], "Greenhouse")
            discovery_payload = json.loads(urlopen.call_args.args[0].data)["messages"][1]["content"]
            self.assertIn("previous_locations", discovery_payload)
            self.assertEqual(
                self.client.post(f"{base}/conversations/{caretaker.json['conversation']['id']}/end", json={}).status_code,
                200,
            )
            # Ada is now in Greenhouse so Lady Eleanor in Foyer is no longer reachable
            self.assertEqual(
                self.client.post(base + "/conversations", json={"player": "Ada", "npc_name": "Lady Eleanor"}).status_code,
                409,
            )

    def test_frontend_and_health(self):
        for path in ["/", "/static/app.js", "/static/styles.css", "/api/health"]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            if path == "/":
                html = response.get_data(as_text=True)
                self.assertIn('id="npc-dialogue-box"', html)
                self.assertIn('id="end-conversation"', html)
                self.assertIn("End conversation", html)
                self.assertIn('id="npc-talk-panel"', html)
                self.assertIn('id="npc-player-location"', html)
                self.assertNotIn('id="npc-name"', html)
                self.assertNotIn('id="npc-start-form"', html)
            elif path == "/static/app.js":
                js = response.get_data(as_text=True)
                self.assertIn("isNpcAtPlayerLocation", js)
            response.close()


if __name__ == "__main__":
    unittest.main()
