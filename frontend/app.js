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

function renderGame(game, focusTitle = false, staged = null) {
  const changedGame = activeGame?.id !== game.id;
  const opening = changedGame || $("active-game").hidden;
  const selectedPlayer = $("player").value;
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
    $("action").value = "";
    $("note-text").value = "";
    $("move-status").textContent = "";
    $("note-status").textContent = "";
  }
  $("session-label").textContent = `Session #${game.id}`;
  $("game-title").textContent = game.title;
  $("game-controls").replaceChildren(...managementButtons("game", game));
  $("game-rules").textContent = game.rules;
  $("player-roster").replaceChildren(...game.players.map((name) => {
    const player = document.createElement("li");
    player.textContent = name;
    return player;
  }));
  $("player").replaceChildren(...game.players.map((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    return option;
  }));
  // Preserve the player's choice during updates to the same session.
  if (!changedGame && game.players.includes(selectedPlayer)) $("player").value = selectedPlayer;

  $("turn-narration").hidden = !latest?.referee_response?.trim();
  $("turn-number").textContent = (latest?.turn_number ?? 0) + 1;
  $("latest-label").hidden = !latest;
  $("latest-label").textContent = latest ? `Latest move · ${latest.player}` : "";
  $("latest-heading").textContent = latest?.referee_response ? "What happened" : latest?.player ?? "Ready to play";
  $("latest-roll").hidden = !latest?.dice_roll;
  $("latest-roll").textContent = latest?.dice_roll ? diceSummary(latest.dice_roll) : "";
  $("latest-action").textContent = latest?.referee_response || latest?.action || "Open the rules to get set up, then submit the first move.";
  $("move-form").hidden = Boolean(game.outcome);
  $("game-result").hidden = !game.outcome;
  $("view-game-result").textContent = game.outcome === "victory" ? "View victory" : "View defeat";
  showPendingRoll(game.pending_roll);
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
    : "Edit the title, rules, or players (one per line). Keep any players who have already recorded moves.";
  const values = kind === "idea" ? item.idea : {title: item.title, rules: item.rules, players: item.players.join("\n")};
  $("edit-fields").replaceChildren(...Object.entries(values).map(([key, value]) => {
    const wrapper = document.createElement("div");
    const label = document.createElement("label");
    label.htmlFor = `edit-${key}`;
    label.textContent = key === "title" ? "Title" : key === "players" ? "Players" : ideaFields[key];
    const input = document.createElement(key === "title" ? "input" : "textarea");
    input.id = `edit-${key}`;
    input.name = key;
    input.value = value;
    input.required = true;
    if (key !== "players") input.maxLength = key === "title" ? 120 : kind === "idea" ? 1200 : 10000;
    if (key !== "title") input.rows = 4;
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
    if (kind === "game") values.players = values.players.split("\n").map((name) => name.trim()).filter(Boolean);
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
  $("message").textContent = "Idea saved. Add players to start a new session.";
}));

$("start-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const game = await api(`/ideas/${savedIdeaId}/instances`, {
      players: $("players").value.split("\n").map((name) => name.trim()).filter(Boolean),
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

perform(async () => {
  await loadIdeas();
  const games = await loadGames();
  const saved = localStorage.getItem("activeGameId");
  if (games.some((game) => String(game.id) === saved)) renderGame(await api(`/games/${saved}`));
});
