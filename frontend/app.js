const $ = (id) => document.getElementById(id);
const views = document.querySelectorAll("main > [data-view]");
let activeGame = null;
let busy = false;
let draft = null;
let savedIdeaId = null;
let sceneGeneration = null;
let sceneRequest = 0;
let displayedScenes = [];
let sceneNeedsRetry = false;
let narrationRequest = 0;
let npcLocationState = null;

const UNKNOWN_LOCATIONS = new Set(["", "unknown", "unspecified", "none", "n/a"]);

function normalizeLocation(location) {
  if (typeof location !== "string") return "";
  return location
    .trim()
    .toLowerCase()
    .replace(/\s+/g, " ")
    .replace(/^(?:in|at|inside|near)\s+/, "")
    .replace(/^(?:the|a|an)\s+/, "")
    .replace(/[.,!?;:]+$/, "")
    .trim();
}

function isKnownLocation(location) {
  return !UNKNOWN_LOCATIONS.has(normalizeLocation(location));
}

function sameLocation(locA, locB) {
  const normA = normalizeLocation(locA);
  const normB = normalizeLocation(locB);
  if (UNKNOWN_LOCATIONS.has(normA) || UNKNOWN_LOCATIONS.has(normB)) return false;
  return normA === normB;
}

function isNpcAtPlayerLocation(playerLoc, npcLoc) {
  if (!isKnownLocation(playerLoc) && !isKnownLocation(npcLoc)) return true;
  return sameLocation(playerLoc, npcLoc);
}

function normalizeNpcName(name) {
  return String(name || "")
    .trim()
    .toLowerCase()
    .replace(/\s+/g, " ")
    .replace(/^(?:the|a|an)\s+/, "")
    .trim();
}

function isNpcTalkableForPlayer(npcName, playerName) {
  if (!npcLocationState) return true;
  const playerLoc = npcLocationState.player_locations?.[playerName] || "Unknown";
  const targetNorm = normalizeNpcName(npcName);
  const matched = (npcLocationState.npcs || []).find((npc) => normalizeNpcName(npc.name) === targetNorm);
  if (matched) return isNpcAtPlayerLocation(playerLoc, matched.location);
  if (isKnownLocation(playerLoc) && (npcLocationState.npcs || []).length) return false;
  return true;
}

function showView(id) {
  if (id !== "active-game" && !$("active-game").hidden) resetNarrationPlayer();
  for (const view of views) view.hidden = view.id !== id;
  $("resume-session").hidden = !activeGame || id === "active-game";
  $("draft-link").hidden = !draft || Boolean(savedIdeaId);
}

function focusView(id) {
  $(id).querySelector("h1").focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

for (const link of document.querySelectorAll("[data-page]")) {
  link.addEventListener("click", (event) => {
    event.preventDefault();
    if (busy) return;
    const view = link.hash.slice(1);
    $("site-menu").hidePopover();
    $("message").textContent = "";
    showView(view);
    focusView(view);
    if (view === "active-game") {
      refreshScene(activeGame.id);
      if (activeGame.outcome) showGameOver();
    }
  });
}

async function api(path, data, method = "POST") {
  const response = await fetch(`/api${path}`, data === undefined && method === "POST" ? {} : {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}

async function perform(task, status = $("message")) {
  if (busy) return;
  busy = true;
  status.textContent = "";
  document.querySelectorAll("button").forEach((button) => { button.disabled = true; });
  try { await task(); }
  catch (error) { status.textContent = error.message; }
  finally {
    busy = false;
    document.querySelectorAll("button").forEach((button) => { button.disabled = false; });
  }
}

async function preloadScene(gameId, current) {
  if (!current) return;
  const mainImage = $("scene-image");
  const currentUrl = `/api/games/${gameId}/scene-images/${current.image_id}`;
  if (mainImage.getAttribute("src") !== currentUrl) {
    const nextImage = new Image();
    nextImage.src = currentUrl;
    await nextImage.decode();
  }
}

function displayScenes(gameId, scenes) {
  const current = scenes.at(-1);
  if (!current) return;
  displayedScenes = scenes;
  for (const scene of scenes) {
    if (scene.turn_number === 0) continue;
    const url = `/api/games/${gameId}/scene-images/${scene.image_id}`;
    const image = document.querySelector(`#history-panel img[data-turn="${scene.turn_number}"]`);
    if (!image) continue;
    image.src = url;
    image.alt = scene.description;
    image.hidden = false;
  }
  const mainImage = $("scene-image");
  mainImage.src = `/api/games/${gameId}/scene-images/${current.image_id}`;
  mainImage.alt = current.description;
  mainImage.hidden = false;
}

function requestScene(gameId, options) {
  const generation = api(`/games/${gameId}/scene`, options);
  sceneGeneration = generation;
  return generation.finally(() => {
    if (sceneGeneration === generation) sceneGeneration = null;
  });
}

async function loadTurnScene(game, signal, replace = false) {
  if (sceneGeneration) await sceneGeneration.catch(() => {});
  signal.throwIfAborted();
  const turn = game.moves.at(-1)?.turn_number ?? 0;
  const path = `/games/${game.id}/scenes`;
  let {scenes} = await api(path);
  signal.throwIfAborted();
  if (replace || !scenes.some((scene) => scene.turn_number === turn)) {
    await requestScene(game.id, {turn, retry: replace});
    signal.throwIfAborted();
    ({scenes} = await api(path));
  }
  signal.throwIfAborted();
  const ready = scenes.filter((scene) => scene.turn_number <= turn);
  if (ready.at(-1)?.turn_number !== turn) throw new Error("The scene image is unavailable. You can retry it.");
  try {
    await preloadScene(game.id, ready.at(-1));
  } catch {
    throw new Error("The saved scene image could not be displayed. You can retry it.");
  }
  return ready;
}

async function withSceneDeadline(task) {
  const controller = new AbortController();
  let timer;
  try {
    return await Promise.race([
      task(controller.signal),
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          const error = new Error("The scene image wasn’t ready after 90 seconds. You can retry it.");
          controller.abort(error);
          reject(error);
        }, 90000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function showSceneResult(scenes, error = "") {
  const latest = scenes.at(-1);
  const previous = scenes.at(-2);
  displayScenes(activeGame.id, scenes);
  sceneNeedsRetry = Boolean(error);
  $("scene-status").textContent = error || (latest && latest.image_id === previous?.image_id ? "Showing the previous scene image." : "");
  $("scene-retry").hidden = false;
}

async function refreshScene(gameId) {
  const requestId = ++sceneRequest;
  const visible = () => activeGame?.id === gameId && !$("active-game").hidden && requestId === sceneRequest;
  try {
    if (sceneGeneration) await sceneGeneration.catch(() => {});
    while (visible()) {
      const existing = await api(`/games/${gameId}/scenes`);
      if (!visible()) return;
      const displayError = await preloadScene(gameId, existing.scenes.at(-1)).catch((error) => error);
      if (!visible()) return;
      if (!displayError) displayScenes(gameId, existing.scenes);
      const turns = new Set(existing.scenes.map((scene) => scene.turn_number));
      const complete = Array.from({length: activeGame.moves.length + 1}, (_, n) => n).every((n) => turns.has(n));
      if (complete) {
        if (displayError) throw new Error("Could not display the saved scene image. Please try again.");
        showSceneResult(existing.scenes);
        return;
      }
      $("scene-status").textContent = "Creating scene images...";
      $("scene-retry").hidden = true;
      await requestScene(gameId, {});
    }
  } catch (error) {
    if (!visible()) return;
    $("scene-status").textContent = error.message;
    $("scene-retry").hidden = false;
    sceneNeedsRetry = true;
  }
}

$("scene-retry").addEventListener("click", () => perform(async () => {
  const game = activeGame;
  if (!game) return;
  ++sceneRequest;
  $("scene-status").textContent = "Preparing the scene image…";
  $("scene-retry").hidden = true;
  try {
    showSceneResult(await withSceneDeadline((signal) => loadTurnScene(game, signal, !sceneNeedsRetry)));
  } catch (error) {
    showSceneResult(displayedScenes, error.message);
  }
}, $("scene-status")));

function resetNarrationPlayer() {
  narrationRequest++;
  const audio = $("narration-audio");
  if (audio.hasAttribute("src")) {
    const url = audio.src;
    audio.removeAttribute("src");
    audio.load();
    URL.revokeObjectURL(url);
  }
  audio.hidden = true;
  $("play-narration").hidden = false;
  $("play-narration").removeAttribute("aria-disabled");
  $("narration-status").textContent = "";
}

$("play-narration").addEventListener("click", async () => {
  const button = $("play-narration");
  const turn = activeGame?.moves.at(-1);
  if (!turn?.referee_response || button.getAttribute("aria-disabled") === "true") return;
  const requestId = ++narrationRequest;
  const status = $("narration-status");
  button.setAttribute("aria-disabled", "true");
  status.textContent = "Preparing narration…";
  try {
    const response = await fetch(`/api/games/${activeGame.id}/moves/${turn.turn_number}/audio`, { method: "POST" });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || "Could not load narration audio. Please try again.");
    }
    const speech = await response.blob();
    if (requestId !== narrationRequest) return;
    const audio = $("narration-audio");
    audio.src = URL.createObjectURL(speech);
    audio.hidden = false;
    if (document.activeElement === button) audio.focus();
    button.hidden = true;
    status.textContent = "";
    try {
      await audio.play();
    } catch {
      if (requestId === narrationRequest) status.textContent = "Use the audio player to start playback.";
    }
  } catch (error) {
    if (requestId === narrationRequest) status.textContent = error.message;
  } finally {
    if (requestId === narrationRequest) button.removeAttribute("aria-disabled");
  }
});

$("narration-audio").addEventListener("error", () => {
  if (!$("narration-audio").hasAttribute("src")) return;
  resetNarrationPlayer();
  $("narration-status").textContent = "Could not play narration audio. Please try again.";
});

function diceLabel(group) {
  const keep = group.keep === "all" ? "" : ` (keep ${group.keep})`;
  return `${group.count}d${group.sides}${keep}`;
}

function diceModifier(value) {
  if (!value) return "";
  return value > 0 ? ` + ${value}` : ` − ${Math.abs(value)}`;
}

function diceSummary(result) {
  const groups = result.dice.map((group) => `${diceLabel(group)} [${group.values.join(", ")}]`);
  return `${groups.join(" + ")}${diceModifier(result.modifier)} → ${result.total}`;
}

function showPendingRoll(pending) {
  $("move-inputs").hidden = Boolean(pending);
  $("dice-check").hidden = !pending;
  if (!pending) return;
  $("dice-action").textContent = `${pending.player} · ${pending.action}`;
  $("dice-reason").textContent = pending.reason;
  $("dice-spec").textContent = pending.dice.map(diceLabel).join(" + ") + diceModifier(pending.modifier);
  $("dice-result").textContent = pending.result ? diceSummary(pending.result) : "";
  $("roll-dice").textContent = pending.result ? "Resolve move" : "Roll dice";
}

function renderPlayerRoster(game) {
  $("player-roster").replaceChildren(...game.players.map((name) => {
    const player = document.createElement("li");
    const loc = npcLocationState?.player_locations?.[name];
    player.textContent = isKnownLocation(loc) ? `${name} · ${loc}` : name;
    return player;
  }));
}

function renderGame(game, focusTitle = false, staged = null) {
  const changedGame = activeGame?.id !== game.id;
  const changedTurn = (activeGame?.moves.at(-1)?.turn_number ?? 0) !== (game.moves.at(-1)?.turn_number ?? 0);
  const opening = changedGame || $("active-game").hidden;
  const selectedPlayer = $("player").value;
  const selectedNpcPlayer = $("npc-player").value;
  if (changedGame || changedTurn || activeGame.title !== game.title || activeGame.rules !== game.rules
      || JSON.stringify(activeGame.players) !== JSON.stringify(game.players)) {
    npcLocationState = null;
    $("npc-suggestions").replaceChildren();
    $("npc-suggestions-status").hidden = true;
    $("npc-player-location").hidden = true;
  }
  if (changedGame || activeGame.title !== game.title || activeGame.rules !== game.rules
      || JSON.stringify(activeGame.players) !== JSON.stringify(game.players)) {
    $("game-status").hidden = true;
    $("game-status-items").replaceChildren();
  }
  const latest = game.moves.at(-1);
  if (changedGame || latest?.id !== activeGame?.moves.at(-1)?.id) resetNarrationPlayer();
  activeGame = game;
  showView("active-game");
  if (changedGame) {
    displayedScenes = [];
    sceneNeedsRetry = false;
    $("scene-image").hidden = true;
    $("scene-image").removeAttribute("src");
    $("scene-status").textContent = "";
    $("scene-retry").hidden = true;
    $("rules-panel").open = false;
    $("history-panel").open = true;
    $("conversations-panel").open = false;
    $("action").value = "";
    $("note-text").value = "";
    $("move-status").textContent = "";
    $("note-status").textContent = "";
    $("npc-message-input").value = "";
    $("npc-chat-status").textContent = "";
    $("npc-start-status").textContent = "";
  }
  $("session-label").textContent = `Session #${game.id}`;
  $("game-title").textContent = game.title;
  $("game-controls").replaceChildren(...managementButtons("game", game));
  $("game-rules").textContent = game.rules;
  renderPlayerRoster(game);
  const playerOptions = () => game.players.map((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    return option;
  });
  $("player").replaceChildren(...playerOptions());
  $("npc-player").replaceChildren(...playerOptions());
  // Preserve the player's choice during updates to the same session.
  if (!changedGame && game.players.includes(selectedPlayer)) $("player").value = selectedPlayer;
  if (!changedGame && game.players.includes(selectedNpcPlayer)) $("npc-player").value = selectedNpcPlayer;
  else $("npc-player").value = $("player").value;
  $("player-picker").hidden = game.players.length <= 1;
  $("npc-player-picker").hidden = game.players.length <= 1;

  const activeConv = game.active_conversation;
  $("turn-narration").hidden = !latest?.referee_response?.trim();
  $("turn-number").textContent = (latest?.turn_number ?? 0) + 1;
  $("latest-label").hidden = !latest;
  $("latest-label").textContent = latest ? `Latest move · ${latest.player}` : "";
  $("latest-heading").textContent = latest?.referee_response ? "What happened" : latest?.player ?? "Ready to play";
  $("latest-roll").hidden = !latest?.dice_roll;
  $("latest-roll").textContent = latest?.dice_roll ? diceSummary(latest.dice_roll) : "";
  $("latest-action").textContent = latest?.referee_response || latest?.action || "Open the rules to get set up, then submit the first move.";
  $("move-form").hidden = Boolean(game.outcome || activeConv);
  $("npc-dialogue-box").hidden = Boolean(game.outcome || !activeConv);
  $("npc-talk-panel").hidden = Boolean(game.outcome || game.pending_roll || activeConv);
  $("game-result").hidden = !game.outcome;
  $("view-game-result").textContent = game.outcome === "victory" ? "View victory" : "View defeat";
  showPendingRoll(game.pending_roll);
  renderActiveConversation(activeConv);
  renderConversationHistory(game);
  $("moves-empty").hidden = Boolean(latest);
  $("moves").replaceChildren(...game.moves.map((move) => {
    const item = document.createElement("li");
    const heading = document.createElement("strong");
    heading.textContent = `Turn ${move.turn_number} · ${move.player}`;
    const text = document.createElement("p");
    text.className = "preserve";
    text.textContent = move.action;
    item.append(heading, text);
    if (move.dice_roll) {
      const roll = document.createElement("p");
      roll.className = "dice-result";
      roll.textContent = diceSummary(move.dice_roll);
      item.append(roll);
    }
    const image = document.createElement("img");
    image.className = "turn-scene";
    image.dataset.turn = String(move.turn_number);
    image.loading = "lazy";
    image.hidden = true;
    if (move.referee_response) {
      const response = document.createElement("p");
      response.className = "preserve";
      response.textContent = move.referee_response;
      item.append(response);
    }
    item.append(image);
    if (move.referee_explanation) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      const ruling = document.createElement("p");
      summary.textContent = "Referee ruling";
      ruling.className = "preserve";
      ruling.textContent = `${move.referee_explanation}\n${move.referee_state}`;
      details.append(summary, ruling);
      item.append(details);
    }
    return item;
  }));
  renderNotes(game.notes);
  if (staged) {
    showSceneResult(staged.scenes, staged.sceneError);
    if (staged.status) showGameStatus(staged.status);
    else refreshGameStatus(game);
  } else {
    refreshGameStatus(game);
    refreshScene(game.id);
  }
  refreshKnownNpcs(game);
  localStorage.setItem("activeGameId", String(game.id));
  if (opening && focusTitle) focusView("active-game");
  if (game.outcome) showGameOver();
}

function showGameOver() {
  const dialog = $("game-over-dialog");
  $("game-over-title").textContent = activeGame.outcome === "victory" ? "Victory" : "Defeat";
  $("game-over-summary").textContent = activeGame.moves.at(-1)?.referee_response || "";
  $("game-over-error").textContent = "";
  if (!dialog.open) dialog.showModal();
}

$("view-game-result").addEventListener("click", showGameOver);
$("game-over-dialog").addEventListener("cancel", (event) => {
  if (busy) event.preventDefault();
});
$("game-over-menu").addEventListener("click", () => {
  $("game-over-dialog").close();
  localStorage.removeItem("activeGameId");
  showView("empty");
  focusView("empty");
});
$("play-again").addEventListener("click", () => perform(async () => {
  const game = await api(`/games/${activeGame.id}/replay`, {});
  $("game-over-dialog").close();
  renderGame(game, true);
  await loadGames();
}, $("game-over-error")));

async function refreshGameStatus(game) {
  const progress = $("game-status-progress");
  progress.textContent = "Updating…";
  progress.hidden = $("game-status").hidden;
  try {
    const status = await api(`/games/${game.id}/status`, {});
    if (activeGame !== game) return;
    showGameStatus(status);
  } catch {
    if (activeGame === game) progress.textContent = "Status could not update.";
  }
}

function showGameStatus(status) {
  const items = status.items.filter(({label}) => !/\bturns?\b/i.test(label));
  $("game-status-items").replaceChildren(...items.map(({label, value}) => {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    const amount = document.createElement("dd");
    name.textContent = label;
    amount.textContent = value;
    row.append(name, amount);
    return row;
  }));
  $("game-status").hidden = !items.length;
  const progress = $("game-status-progress");
  progress.hidden = status.current || !items.length;
  progress.textContent = "Showing the last saved status.";
}

function renderActiveConversation(conv) {
  const container = $("npc-messages");
  if (!conv) {
    container.replaceChildren();
    return;
  }
  const where = isKnownLocation(conv.location) ? ` · ${conv.location}` : "";
  $("npc-dialogue-heading").textContent = `${conv.npc_name} · speaking as ${conv.player}${where}`;
  $("npc-messages-empty").hidden = Boolean(conv.messages.length);
  container.replaceChildren(...conv.messages.map((msg) => {
    const bubble = document.createElement("div");
    bubble.className = `npc-bubble ${msg.sender_type === "player" ? "is-player" : "is-npc"}`;
    const speaker = document.createElement("strong");
    speaker.className = "npc-bubble-speaker";
    speaker.textContent = msg.sender_name;
    const text = document.createElement("p");
    text.className = "preserve";
    text.textContent = msg.content;
    bubble.append(speaker, text);
    return bubble;
  }));
  container.scrollTop = container.scrollHeight;
}

function renderConversationHistory(game) {
  if (!game) return;
  const ended = (game.conversations || []).filter((conv) => conv.status === "ended");
  $("conversations-count").textContent = String(ended.length);
  $("conversations-empty").hidden = Boolean(ended.length);
  const canTalk = !game.outcome && !game.active_conversation && !game.pending_roll;
  const currentPlayer = $("npc-player").value;
  $("past-conversations").replaceChildren(...ended.map((conv) => {
    const item = document.createElement("li");
    const heading = document.createElement("strong");
    const when = conv.after_turn === 0 ? "Before Turn 1" : `After Turn ${conv.after_turn}`;
    const where = isKnownLocation(conv.location) ? ` · ${conv.location}` : "";
    heading.textContent = `${when}${where} · ${conv.player} & ${conv.npc_name}`;
    item.append(heading);
    if (!conv.messages.length) {
      const empty = document.createElement("p");
      empty.className = "note";
      empty.textContent = "No messages exchanged.";
      item.append(empty);
    } else {
      const list = document.createElement("ul");
      list.className = "npc-transcript";
      list.append(...conv.messages.map((msg) => {
        const line = document.createElement("li");
        const speaker = document.createElement("strong");
        speaker.textContent = `${msg.sender_name}: `;
        const content = document.createElement("span");
        content.className = "preserve";
        content.textContent = msg.content;
        line.append(speaker, content);
        return line;
      }));
      item.append(list);
    }
    if (canTalk && isNpcTalkableForPlayer(conv.npc_name, currentPlayer)) {
      const talkAgain = document.createElement("button");
      talkAgain.type = "button";
      talkAgain.className = "talk-again-btn";
      talkAgain.textContent = `Talk to ${conv.npc_name} again`;
      talkAgain.disabled = busy;
      talkAgain.addEventListener("click", () => startNpcConversation(conv.npc_name, currentPlayer, $("npc-start-status")));
      item.append(talkAgain);
    }
    return item;
  }));
}

function renderNpcSuggestions() {
  const container = $("npc-suggestions");
  const status = $("npc-suggestions-status");
  const locationBadge = $("npc-player-location");
  if (!npcLocationState || !activeGame) {
    container.replaceChildren();
    locationBadge.hidden = true;
    return;
  }
  const selectedPlayer = $("npc-player").value;
  const playerLoc = npcLocationState.player_locations?.[selectedPlayer] || "Unknown";
  if (isKnownLocation(playerLoc)) {
    locationBadge.textContent = `${selectedPlayer}’s location: ${playerLoc}`;
    locationBadge.hidden = false;
  } else {
    locationBadge.hidden = true;
  }

  const talkable = (npcLocationState.npcs || []).filter((npc) =>
    isNpcAtPlayerLocation(playerLoc, npc.location)
  );
  container.replaceChildren(...talkable.map(({ name, role }) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "npc-chip";
    button.disabled = busy;
    if (role) button.title = role;
    const label = document.createElement("span");
    label.className = "npc-chip-name";
    label.textContent = name;
    button.append(label);
    if (role) {
      const meta = document.createElement("span");
      meta.className = "npc-chip-role";
      meta.textContent = role;
      button.append(meta);
    }
    button.addEventListener("click", () => startNpcConversation(name, $("npc-player").value, $("npc-start-status")));
    return button;
  }));

  if (talkable.length) {
    status.textContent = "";
    status.hidden = true;
  } else {
    status.textContent = isKnownLocation(playerLoc)
      ? `No NPCs are currently at ${playerLoc}.`
      : "No NPCs are available to talk to here yet.";
    status.hidden = false;
  }
}

async function refreshKnownNpcs(game) {
  const status = $("npc-suggestions-status");
  if (!$("npc-suggestions").children.length) {
    status.textContent = "Checking locations and NPCs…";
    status.hidden = false;
  }
  try {
    const result = await api(`/games/${game.id}/npcs`, {});
    if (activeGame !== game) return;
    npcLocationState = result;
    renderPlayerRoster(game);
    renderNpcSuggestions();
    renderConversationHistory(game);
  } catch {
    if (activeGame === game) {
      status.textContent = "Could not load NPCs for this location.";
      status.hidden = false;
    }
  }
}

async function startNpcConversation(npcName, playerName, statusEl = $("npc-start-status")) {
  if (!activeGame || activeGame.outcome || activeGame.pending_roll || activeGame.active_conversation) return;
  await perform(async () => {
    const cleanName = npcName.trim();
    statusEl.textContent = `Approaching ${cleanName}…`;
    const result = await api(`/games/${activeGame.id}/conversations`, {
      player: playerName,
      npc_name: cleanName,
    });
    statusEl.textContent = "";
    renderGame(result.game);
    $("npc-chat-status").textContent = "";
    $("npc-message-input").focus({ preventScroll: true });
  }, statusEl);
}

function renderNotes(notes) {
  $("notes-empty").hidden = Boolean(notes.length);
  $("game-notes").replaceChildren(...notes.map((note) => {
    const item = document.createElement("li");
    const text = document.createElement("p");
    text.id = `journal-note-${note.id}`;
    text.className = "preserve";
    text.textContent = note.text;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Remove";
    remove.setAttribute("aria-describedby", text.id);
    remove.disabled = busy;
    remove.addEventListener("click", () => perform(async () => {
      const result = await api(`/games/${activeGame.id}/notes/${note.id}`, undefined, "DELETE");
      activeGame.notes = result.notes;
      renderNotes(result.notes);
      $("note-text").focus({ preventScroll: true });
      $("note-status").textContent = "Note removed.";
    }, $("note-status")));
    item.append(text, remove);
    return item;
  }));
}

function filterLibrary(id, missing, noMatch) {
  const query = $("library-search").value.trim().toLowerCase();
  const entries = Array.from($(id).querySelectorAll("[data-title]"));
  for (const entry of entries) {
    entry.hidden = !entry.dataset.title.toLowerCase().includes(query);
  }
  const status = $(`${id}-status`);
  status.textContent = !entries.length ? missing : entries.every((entry) => entry.hidden) ? noMatch : "";
  status.hidden = !status.textContent;
}

function filterGames() {
  filterLibrary("games", "No play sessions yet.", "No play sessions match your search.");
}

function filterIdeas() {
  filterLibrary("ideas", "No saved ideas yet.", "No saved ideas match your search.");
}

$("library-search").addEventListener("input", () => {
  filterIdeas();
  filterGames();
});

async function loadGames() {
  const result = await api("/games");
  $("games").replaceChildren(...result.games.map((game) => {
    const row = document.createElement("div");
    row.className = "library-entry";
    row.dataset.title = game.title;
    const button = document.createElement("button");
    button.textContent = `${game.title} · Session #${game.id}`;
    button.disabled = busy;
    button.addEventListener("click", () => perform(async () => renderGame(await api(`/games/${game.id}`), true)));
    row.append(button, deleteButton("game", game));
    return row;
  }));
  filterGames();
  return result.games;
}

const ideaFields = {premise: "Premise", objective: "Objective", setup: "Setup", turns: "Each turn", rules: "Rules", ending: "How to end the game"};

function renderIdea(idea, id = null) {
  const opening = $("review").hidden;
  draft = idea;
  savedIdeaId = id;
  showView("review");
  $("idea-title").textContent = idea.title;
  $("idea-controls").replaceChildren(...(id ? managementButtons("idea", {id, idea}) : []));
  $("review-status").textContent = id ? "SAVED GAME IDEA" : "2. REVIEW YOUR IDEA";
  $("idea-details").replaceChildren(...Object.entries(ideaFields).map(([key, label]) => {
    const section = document.createElement("div");
    const heading = document.createElement("h2");
    heading.textContent = label;
    const text = document.createElement("p");
    text.className = "preserve";
    text.textContent = idea[key];
    section.append(heading, text);
    return section;
  }));
  $("save-idea").hidden = Boolean(id);
  $("start-form").hidden = !id;
  if (opening) focusView("review");
}

async function loadIdeas() {
  const result = await api("/ideas");
  $("ideas").replaceChildren(...result.ideas.map((saved) => {
    const row = document.createElement("div");
    row.className = "library-entry";
    row.dataset.title = saved.idea.title;
    const button = document.createElement("button");
    button.textContent = saved.idea.title;
    button.disabled = busy;
    button.addEventListener("click", () => renderIdea(saved.idea, saved.id));
    row.append(button, deleteButton("idea", saved));
    return row;
  }));
  filterIdeas();
}

let editing = null;

function managementButtons(kind, item) {
  const edit = document.createElement("button");
  edit.textContent = "Edit";
  edit.addEventListener("click", () => openEditor(kind, item));
  return [edit, deleteButton(kind, item)];
}

function deleteButton(kind, item) {
  const remove = document.createElement("button");
  remove.textContent = "Delete";
  remove.className = "danger";
  remove.disabled = busy;
  remove.setAttribute("aria-label", kind === "idea" ? `Delete saved idea ${item.idea.title}`
    : `Delete ${item.title}, session ${item.id}`);
  remove.addEventListener("click", () => {
    const warning = kind === "idea"
      ? `Delete the saved game idea “${item.idea.title}”? Existing play sessions will be kept.`
      : `Delete ${item.title} (session #${item.id}), including its move history and journal? This cannot be undone.`;
    if (!window.confirm(warning)) return;
    perform(async () => {
      await api(`/${kind === "idea" ? "ideas" : "games"}/${item.id}`, undefined, "DELETE");
      if (kind === "game") {
        if (activeGame?.id === item.id) {
          activeGame = null;
          localStorage.removeItem("activeGameId");
        }
      } else if (savedIdeaId === item.id) {
        draft = null;
        savedIdeaId = null;
      }
      showView("library-panel");
      focusView("library-panel");
      await loadIdeas();
      await loadGames();
      $("message").textContent = kind === "idea" ? "Game idea deleted. Existing sessions are still available." : "Play session deleted.";
    });
  });
  return remove;
}

function openEditor(kind, item) {
  editing = {kind, item};
  $("edit-error").textContent = "";
  $("edit-heading").textContent = kind === "idea" ? "Edit saved game idea" : "Edit play session";
  $("edit-note").textContent = kind === "idea"
    ? "Changes apply to future sessions. Existing sessions keep their own rules."
    : "Edit the title, rules, or player name. Keep the player name if moves have already been recorded.";
  const values = kind === "idea" ? item.idea : {title: item.title, rules: item.rules, players: item.players[0] || ""};
  $("edit-fields").replaceChildren(...Object.entries(values).map(([key, value]) => {
    const wrapper = document.createElement("div");
    const label = document.createElement("label");
    label.htmlFor = `edit-${key}`;
    label.textContent = key === "title" ? "Title" : key === "players" ? "Player name" : ideaFields[key];
    const singleLine = key === "title" || key === "players";
    const input = document.createElement(singleLine ? "input" : "textarea");
    input.id = `edit-${key}`;
    input.name = key;
    input.value = value;
    input.required = true;
    input.maxLength = key === "players" ? 80 : key === "title" ? 120 : kind === "idea" ? 1200 : 10000;
    if (!singleLine) input.rows = 4;
    wrapper.append(label, input);
    return wrapper;
  }));
  $("edit-dialog").showModal();
}

$("cancel-edit").addEventListener("click", () => $("edit-dialog").close());
$("edit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const {kind, item} = editing;
    const values = Object.fromEntries(new FormData($("edit-form")));
    if (kind === "game") values.players = [values.players.trim()].filter(Boolean);
    try {
      const result = await api(`/${kind === "idea" ? "ideas" : "games"}/${item.id}`,
        kind === "idea" ? {idea: values} : values, "PUT");
      if (kind === "idea") renderIdea(result.idea, result.id);
      else renderGame(result);
      $("edit-dialog").close();
      await loadIdeas();
      await loadGames();
      $("message").textContent = "Changes saved.";
    } catch (error) {
      $("edit-error").textContent = error.message;
    }
  });
});

$("create-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    $("message").textContent = "Developing your game idea…";
    const result = await api("/ideas/draft", {
      genre: $("genre").value,
      subgenre: $("subgenre").value.trim(),
      timeframe: $("timeframe").value,
      location: $("location").value,
      details: $("details").value,
      complexity: $("complexity").value,
    });
    renderIdea(result.idea);
    $("revision").value = "";
    $("message").textContent = "Review your idea below. Request changes or approve it when ready.";
  });
});

$("revision-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    $("message").textContent = "Revising your game idea…";
    const result = await api("/ideas/draft", {prompt: $("revision").value, idea: draft});
    renderIdea(result.idea);
    $("revision").value = "";
    $("message").textContent = "Updated idea ready for review.";
  });
});

$("save-idea").addEventListener("click", () => perform(async () => {
  const result = await api("/ideas", {idea: draft});
  renderIdea(result.idea, result.id);
  await loadIdeas();
  $("message").textContent = "Idea saved. Enter your name to start a new session.";
}));

$("start-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const game = await api(`/ideas/${savedIdeaId}/instances`, {
      players: [$("players").value.trim()].filter(Boolean),
    });
    renderGame(game, true);
    await loadGames();
  });
});

$("move-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (activeGame?.pending_roll || activeGame?.outcome) return;
  perform(async () => {
    const action = $("action").value;
    $("move-status").textContent = "The referee is reviewing your move…";
    const result = await api(`/games/${activeGame.id}/moves`, {
      player: $("player").value, action,
    });
    if (result.pending_roll) {
      activeGame.pending_roll = result.pending_roll;
      showPendingRoll(result.pending_roll);
      $("move-status").textContent = "";
      return;
    }
    await showMoveOutcome(result, action);
  }, $("move-status"));
});

async function showMoveOutcome({game, ruling}, action) {
  if (ruling.consumes_turn) {
    ++sceneRequest;
    $("move-status").textContent = "Preparing the next scene…";
    let scenes = displayedScenes;
    let sceneError = "";
    let imageReady = false;
    let status;
    try {
      await withSceneDeadline(async (signal) => {
        const statusRequest = api(`/games/${game.id}/status`, {}).then((report) => { status = report; }).catch(() => {});
        scenes = await loadTurnScene(game, signal);
        imageReady = true;
        await statusRequest;
      });
    } catch (error) {
      if (!imageReady) sceneError = error.message;
    }
    renderGame(game, false, {scenes, sceneError, status});
  } else if (activeGame.pending_roll) {
    renderGame(game);
  }
  if (!ruling.accepted) {
    const roll = ruling.dice_roll ? `${diceSummary(ruling.dice_roll)}\n` : "";
    $("move-status").textContent = `${roll}Move rejected. ${ruling.response}\n${ruling.explanation}`;
    return;
  }
  if ($("action").value === action) $("action").value = "";
  $("move-status").textContent = game.outcome ? "" : ruling.consumes_turn ? "Move accepted." : ruling.response;
}

$("roll-dice").addEventListener("click", () => {
  perform(async () => {
    let pending = activeGame?.pending_roll;
    if (!pending) return;
    const path = `/games/${activeGame.id}/moves`;
    if (!pending.result) {
      ({pending_roll: pending} = await api(`${path}/roll`, {token: pending.token}));
      activeGame.pending_roll = pending;
      showPendingRoll(pending);
    }
    $("move-status").textContent = "Resolving your move…";
    await showMoveOutcome(await api(`${path}/resolve`, {token: pending.token}), pending.action);
  }, $("move-status"));
});

$("note-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const input = $("note-text");
    const text = input.value;
    const result = await api(`/games/${activeGame.id}/notes`, { text });
    activeGame.notes = result.notes;
    renderNotes(result.notes);
    if (input.value === text) input.value = "";
    $("note-status").textContent = "Note added.";
  }, $("note-status"));
});

$("npc-player").addEventListener("change", () => {
  $("npc-start-status").textContent = "";
  renderNpcSuggestions();
  renderConversationHistory(activeGame);
});

$("npc-message-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const conv = activeGame?.active_conversation;
  if (!conv || activeGame?.outcome) return;
  perform(async () => {
    const input = $("npc-message-input");
    const message = input.value;
    $("npc-chat-status").textContent = `Waiting for ${conv.npc_name}…`;
    const result = await api(`/games/${activeGame.id}/conversations/${conv.id}/messages`, { message });
    if (input.value === message) input.value = "";
    $("npc-chat-status").textContent = "";
    renderGame(result.game);
    $("npc-message-input").focus({ preventScroll: true });
  }, $("npc-chat-status"));
});

$("npc-message-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!busy) $("npc-message-form").requestSubmit();
  }
});

$("end-conversation").addEventListener("click", () => {
  const conv = activeGame?.active_conversation;
  if (!conv) return;
  perform(async () => {
    $("npc-chat-status").textContent = "Ending conversation…";
    const result = await api(`/games/${activeGame.id}/conversations/${conv.id}/end`, {});
    $("npc-chat-status").textContent = "";
    renderGame(result.game);
    $("move-status").textContent = `Conversation with ${conv.npc_name} ended.`;
    $("action").focus({ preventScroll: true });
  }, $("npc-chat-status"));
});

perform(async () => {
  await loadIdeas();
  const games = await loadGames();
  const saved = localStorage.getItem("activeGameId");
  if (games.some((game) => String(game.id) === saved)) renderGame(await api(`/games/${saved}`));
});
