CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    genre TEXT,
    outcome TEXT CHECK (outcome IN ('victory', 'defeat')),
    rules TEXT NOT NULL,
    players_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games(id),
    turn_number INTEGER NOT NULL,
    player TEXT NOT NULL,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(game_id, turn_number)
);

-- Additive schema upgrade: existing games and move histories are preserved.
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS move_audio (
    move_id INTEGER PRIMARY KEY REFERENCES moves(id) ON DELETE CASCADE,
    audio_data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_rolls (
    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    token TEXT NOT NULL,
    player TEXT NOT NULL,
    action TEXT NOT NULL,
    request_json TEXT NOT NULL,
    result_json TEXT
);
CREATE TABLE IF NOT EXISTS idea_instances (
    game_id INTEGER PRIMARY KEY REFERENCES games(id),
    idea_id INTEGER NOT NULL REFERENCES ideas(id)
);

CREATE TABLE IF NOT EXISTS scenes (
    game_id INTEGER PRIMARY KEY REFERENCES games(id),
    description TEXT NOT NULL,
    image_data TEXT NOT NULL,
    turn_number INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scene_images (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games(id),
    description TEXT NOT NULL,
    image_data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scene_turns (
    game_id INTEGER NOT NULL REFERENCES games(id),
    turn_number INTEGER NOT NULL,
    image_id INTEGER NOT NULL REFERENCES scene_images(id),
    PRIMARY KEY (game_id, turn_number)
);

CREATE TABLE IF NOT EXISTS game_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    text TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS game_notes_by_game ON game_notes(game_id, id);

CREATE TABLE IF NOT EXISTS game_status (
    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    setup_hash TEXT NOT NULL,
    turn_number INTEGER NOT NULL,
    items_json TEXT NOT NULL
);
