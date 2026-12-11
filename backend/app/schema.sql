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

CREATE TABLE IF NOT EXISTS dev_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER REFERENCES games(id) ON DELETE CASCADE,
    turn_number INTEGER,
    source TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS dev_logs_by_game ON dev_logs(game_id, id);

CREATE TABLE IF NOT EXISTS game_npcs (
    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    setup_hash TEXT NOT NULL,
    turn_number INTEGER NOT NULL,
    npcs_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS npc_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    after_turn INTEGER NOT NULL,
    player TEXT NOT NULL,
    npc_name TEXT NOT NULL,
    location TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'ended')) DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at TEXT
);

CREATE INDEX IF NOT EXISTS npc_conversations_by_game ON npc_conversations(game_id, id);

CREATE TABLE IF NOT EXISTS npc_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES npc_conversations(id) ON DELETE CASCADE,
    sender_type TEXT NOT NULL CHECK (sender_type IN ('player', 'npc')),
    sender_name TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS npc_messages_by_conv ON npc_messages(conversation_id, id);
