// Веб-интерфейс anime-gallery: сетка, фильтры, облака тегов, просмотр, калибровка и практика.
// Умные коллекции, персонажи и «Мой вкус» — в discover.js.
// Данные из базы вставляются только как текст (textContent), без innerHTML.

import { createDiscover } from "/discover.js";

const PAGE = 200;
const GAP = 8;
const OVERSCAN = 2;
const CHECKS = ["mono", "hide_drawn", "hide_unsuitable", "show_hidden"];
const RANGES = ["diff", "lines", "tone", "subject"];
const FILTER_KEYS = [
  "q", "cloud", "levels", "kind", "stars", "collection", "suggest", "unlabeled", "recommend",
  ...CHECKS,
  ...RANGES.flatMap((name) => [`${name}_min`, `${name}_max`]),
];
const CATEGORIES = {
  rating: "Оценка возраста", character: "Персонажи", general: "Общие", manual: "Мои",
};
const AXES = { lines: "Линии", tone: "Тон", subject: "Сюжет" };

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

// ---------- запросы ----------

async function api(path, { method = "GET", body } = {}) {
  const headers = method === "GET" ? {} : { "X-Gallery": "1" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `ошибка ${response.status}`;
    throw Object.assign(new Error(detail), { status: response.status });
  }
  return data;
}

let toastTimer = 0;
function toast(text, isError = false) {
  const box = $("#toast");
  box.textContent = text;
  box.classList.toggle("error", isError);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 3500);
}

window.addEventListener("unhandledrejection", (event) => {
  toast(event.reason?.message || String(event.reason), true);
});

// ---------- состояние в URL ----------

const state = {
  params: new URLSearchParams(location.search),
  tile: Number(localStorage.getItem("tile")) || 180,
  collections: [],
  clouds: [],
  selection: new Set(),
  anchor: null,
};

const recommending = () => Boolean(state.params.get("recommend"));
const sortName = () => state.params.get("sort") || (recommending() ? "taste" : "added");
// Для дат, размера, звёзд и «понравится» сначала новые и большие, для остального — наоборот.
const DESC_SORTS = ["mtime", "added", "size", "stars", "taste"];
const sortOrder = () => state.params.get("order")
  || (DESC_SORTS.includes(sortName()) ? "desc" : "asc");
const seed = () => Number(state.params.get("seed")) || 1;

function filterParams() {
  const result = new URLSearchParams();
  for (const key of FILTER_KEYS) {
    if (state.params.get(key)) result.set(key, state.params.get(key));
  }
  return result;
}

function listParams() {
  const result = filterParams();
  result.set("sort", sortName());
  result.set("order", sortOrder());
  if (sortName() === "random") result.set("seed", seed());
  // В режиме «может понравиться» при равенстве главной сортировки решает вкус.
  if (recommending() && sortName() !== "taste") result.set("then", "taste");
  return result;
}

function writeUrl() {
  const query = state.params.toString();
  history.replaceState(null, "", query ? `?${query}` : location.pathname);
}

function setParam(key, value) {
  if (value === "" || value === null || value === false) state.params.delete(key);
  else state.params.set(key, value === true ? "1" : value);
}

function applyFilters(changes) {
  for (const [key, value] of Object.entries(changes)) setParam(key, value);
  writeUrl();
  syncControls();
  clearSelection();
  reloadList();
}

// ---------- список и виртуальная сетка ----------

function createList(params) {
  const pages = new Map();
  const list = { params: params.toString(), total: 0, unknown: [], pages };
  list.page = (number) => {
    if (!pages.has(number)) {
      const request = api(`/api/images?${list.params}&cursor=${number * PAGE}`).then((data) => {
        list.total = data.total;
        list.unknown = data.unknown;
        pages.set(number, data.items);
        return data.items;
      }, (error) => {
        pages.delete(number);
        throw error;
      });
      pages.set(number, request);
    }
    return Promise.resolve(pages.get(number));
  };
  list.get = async (index) => (await list.page(Math.floor(index / PAGE)))[index % PAGE];
  list.peek = (index) => {
    const page = pages.get(Math.floor(index / PAGE));
    return Array.isArray(page) ? page[index % PAGE] : undefined;
  };
  return list;
}

let list = null;
const tiles = new Map();
let geometry = { columns: 1, cell: 180 };

async function reloadList({ keepScroll = false } = {}) {
  const next = createList(listParams());
  const scroll = keepScroll ? $("#scroller").scrollTop : 0;
  await next.page(0);
  // Пока шёл запрос, фильтры могли измениться ещё раз.
  if (next.params !== listParams().toString()) return;
  list = next;
  for (const tile of tiles.values()) tile.remove();
  tiles.clear();
  $("#total").textContent = `картинок: ${list.total}`;
  $("#unknown").textContent = list.unknown.length ? `Нет таких тегов: ${list.unknown}` : "";
  $("#empty").hidden = list.total > 0;
  layout();
  $("#scroller").scrollTop = scroll;
  render();
}

function layout() {
  const width = $("#grid").clientWidth;
  const columns = Math.max(1, Math.floor((width + GAP) / (state.tile + GAP)));
  const cell = Math.floor((width - GAP * (columns - 1)) / columns);
  geometry = { columns, cell };
  const rows = list ? Math.ceil(list.total / columns) : 0;
  $("#grid").style.height = `${Math.max(0, rows * (cell + GAP) - GAP)}px`;
  for (const [index, tile] of tiles) place(tile, index);
}

function place(tile, index) {
  const { columns, cell } = geometry;
  tile.style.left = `${(index % columns) * (cell + GAP)}px`;
  tile.style.top = `${Math.floor(index / columns) * (cell + GAP)}px`;
  tile.style.width = tile.style.height = `${cell}px`;
}

function render() {
  if (!list) return;
  const { columns, cell } = geometry;
  const scroller = $("#scroller");
  const firstRow = Math.floor(scroller.scrollTop / (cell + GAP)) - OVERSCAN;
  const lastRow = Math.ceil((scroller.scrollTop + scroller.clientHeight) / (cell + GAP)) + OVERSCAN;
  const first = Math.max(0, firstRow * columns);
  const last = Math.min(list.total, lastRow * columns);
  for (const [index, tile] of tiles) {
    if (index < first || index >= last) {
      tile.remove();
      tiles.delete(index);
    }
  }
  for (let index = first; index < last; index += 1) {
    if (!tiles.has(index)) addTile(index);
  }
}

function addTile(index) {
  const tile = el("div", { className: "tile" });
  tile.dataset.index = index;
  place(tile, index);
  tiles.set(index, tile);
  $("#grid").append(tile);
  const known = list.peek(index);
  if (known) {
    fillTile(tile, known);
    return;
  }
  const owner = list;
  owner.get(index).then((item) => {
    if (owner === list && tiles.get(index) === tile && item) fillTile(tile, item);
  });
}

function fillTile(tile, item) {
  tile.dataset.id = item.id;
  tile.classList.toggle("selected", state.selection.has(item.id));
  const flags = [["drawn", "✓", "нарисовано"], ["hidden", "⊘", "скрыто"]]
    .filter(([name]) => item.flags[name])
    .map(([, mark, title]) => el("span", { title }, mark));
  if (item.flags.stars) {
    flags.unshift(el("span", { title: "насколько нравится" }, `★${item.flags.stars}`));
  }
  tile.title = item.why?.length ? `Совпадает: ${item.why.join(", ")}` : "";
  const cloud = activeCloud();
  tile.replaceChildren(
    el("img", { src: item.thumb, alt: "", draggable: false, decoding: "async" }),
    item.matched && cloud ? el("span", { className: "match", title: "совпало тегов облака" },
      `${item.matched}/${cloud.tags.length}`) : "",
    item.level ? el("span", { className: `badge l${item.level}` }, String(item.level)) : "",
    el("div", { className: "icons" }, ...flags),
    el("button", {
      className: "tile-ui stars-btn",
      title: "Насколько нравится",
      onclick: (event) => openStarMenu(event.currentTarget, item),
    }, `${item.flags.stars ? "★" : "☆"} ${item.flags.stars || 0}`),
    el("button", {
      className: "tile-ui del-btn",
      title: "Удалить картинку навсегда",
      onclick: () => deleteImage(item),
    }, "🗑"),
  );
}

// ---------- звёзды и удаление прямо на плитке ----------

let starMenu = null;

function closeStarMenu() {
  starMenu?.remove();
  starMenu = null;
}

function openStarMenu(button, item) {
  closeStarMenu();
  const box = button.getBoundingClientRect();
  starMenu = el("div", { className: "star-menu" },
    ...[5, 4, 3, 2, 1, 0].map((stars) => el("button", {
      className: stars === item.flags.stars ? "on" : "",
      onclick: () => {
        closeStarMenu();
        rateTile(item, stars);
      },
    }, stars ? `${"★".repeat(stars)}` : "☆ нет оценки")));
  Object.assign(starMenu.style, { left: `${box.left}px`, top: `${box.bottom + 2}px` });
  document.body.append(starMenu);
  // Меню не должно выходить за нижний край окна.
  const menu = starMenu.getBoundingClientRect();
  if (menu.bottom > window.innerHeight) {
    starMenu.style.top = `${Math.max(0, box.top - menu.height - 2)}px`;
  }
}

async function rateTile(item, stars) {
  const flags = await api(`/api/images/${item.id}/flags`, { method: "PUT", body: { stars } });
  patchItem(item.id, { flags });
  toast(stars ? `Звёзды: ${stars}` : "Оценка «нравится» снята");
}

async function deleteImage(item) {
  const text = "Удалить картинку навсегда?\n\nФайл будет стёрт с диска (во всех папках "
    + "коллекции), а превью и все данные — теги, оценки, коллекции — удалены из базы. "
    + "Отменить это нельзя.";
  if (!confirm(text)) return;
  await api(`/api/images/${item.id}`, { method: "DELETE" });
  state.selection.delete(item.id);
  toast("Картинка удалена");
  await reloadList({ keepScroll: true });
  updateSelection();
  loadStats();
  loadCollections();
  loadClouds();
  discover.loadSmart();
}

function refreshTiles() {
  for (const [index, tile] of tiles) {
    const item = list.peek(index);
    if (item) fillTile(tile, item);
  }
}

// ---------- выделение ----------

function clearSelection() {
  state.selection.clear();
  state.anchor = null;
  updateSelection();
}

function updateSelection() {
  for (const tile of tiles.values()) {
    tile.classList.toggle("selected", state.selection.has(Number(tile.dataset.id)));
  }
  $("#batch").hidden = state.selection.size === 0;
  $("#batch-count").textContent = `Выбрано: ${state.selection.size}`;
}

async function idsBetween(start, end) {
  const data = await api(`/api/image-ids?${list.params}&start=${start}&end=${end}`);
  return data.ids;
}

async function clickTile(event, tile) {
  const index = Number(tile.dataset.index);
  const id = Number(tile.dataset.id);
  if (!id) return;
  if (event.shiftKey && state.anchor !== null) {
    const ids = await idsBetween(Math.min(state.anchor, index), Math.max(state.anchor, index) + 1);
    ids.forEach((found) => state.selection.add(found));
  } else if (event.ctrlKey || event.metaKey || event.shiftKey) {
    if (!state.selection.delete(id)) state.selection.add(id);
    state.anchor = index;
  } else {
    openViewer(list, index);
    return;
  }
  updateSelection();
}

/** Позиции плиток, которых касается рамка (координаты внутри сетки). */
function indicesInRect(left, top, right, bottom) {
  const { columns, cell } = geometry;
  const step = cell + GAP;
  const result = [];
  const lastRow = Math.min(Math.floor(bottom / step), Math.ceil(list.total / columns) - 1);
  for (let row = Math.max(0, Math.floor(top / step)); row <= lastRow; row += 1) {
    for (let column = 0; column < columns; column += 1) {
      const index = row * columns + column;
      const x = column * step;
      const y = row * step;
      if (index < list.total && x <= right && x + cell >= left && y <= bottom && y + cell >= top) {
        result.push(index);
      }
    }
  }
  return result;
}

async function selectRect(rect, additive) {
  const indices = indicesInRect(...rect);
  if (!additive) state.selection.clear();
  if (indices.length) {
    const first = indices[0];
    const ids = await idsBetween(first, indices[indices.length - 1] + 1);
    indices.forEach((index) => {
      if (ids[index - first] !== undefined) state.selection.add(ids[index - first]);
    });
  }
  updateSelection();
}

let suppressClick = false;

function startBand(down) {
  const scroller = $("#scroller");
  const box = scroller.getBoundingClientRect();
  if (down.button !== 0 || down.clientX > box.left + scroller.clientWidth) return;
  const point = (event) => {
    const grid = $("#grid").getBoundingClientRect();
    return [event.clientX - grid.left, event.clientY - grid.top];
  };
  const origin = point(down);
  let rect = null;
  const move = (event) => {
    if (!rect && Math.hypot(event.clientX - down.clientX, event.clientY - down.clientY) < 6) return;
    if (event.clientY > box.bottom - 30) scroller.scrollTop += 20;
    if (event.clientY < box.top + 30) scroller.scrollTop -= 20;
    const [x, y] = point(event);
    rect = [Math.min(x, origin[0]), Math.min(y, origin[1]),
      Math.max(x, origin[0]), Math.max(y, origin[1])];
    const grid = $("#grid");
    Object.assign($("#band").style, {
      left: `${rect[0] + grid.offsetLeft}px`, top: `${rect[1] + grid.offsetTop}px`,
      width: `${rect[2] - rect[0]}px`, height: `${rect[3] - rect[1]}px`,
    });
    $("#band").hidden = false;
  };
  const up = (event) => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
    $("#band").hidden = true;
    if (!rect) return;
    suppressClick = true;
    setTimeout(() => { suppressClick = false; }, 0);
    selectRect(rect, event.ctrlKey || event.metaKey);
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
}

// ---------- пакетные действия ----------

async function runBatch(button, action = button.dataset.batch) {
  if (action === "clear") {
    clearSelection();
    return;
  }
  const ids = [...state.selection];
  const post = (path, body) => api(path, { method: "POST", body: { ids, ...body } });
  let result;
  if (action.startsWith("tag-")) {
    const name = $("#batch-tag").value.trim();
    if (!name) return;
    const adding = action === "tag-add";
    const verb = adding ? "Добавить" : "Убрать";
    if (ids.length > 20 && !confirm(`${verb} тег «${name}» у ${ids.length} картинок?`)) return;
    // Имя приводится к виду тега модели: пробелы превращаются в «_».
    const tag = name.toLowerCase().split(/\s+/).join("_");
    result = await post("/api/batch/tags", adding ? { add: [tag] } : { remove: [tag] });
  } else if (action.startsWith("collection-")) {
    const collection = Number($("#batch-collection").value);
    if (!collection) {
      toast("Сначала создай коллекцию в панели слева");
      return;
    }
    result = await post("/api/batch/collection",
      { collection_id: collection, action: action.split("-")[1] });
    loadCollections();
  } else if (action === "stars") {
    const stars = Number(button.value);
    button.value = "";
    if (ids.length > 20 && !confirm(`Изменить звёзды у ${ids.length} картинок?`)) return;
    result = await post("/api/batch/flags", { stars });
  } else {
    result = await post("/api/batch/flags", { [action]: button.dataset.value === "1" });
  }
  const removed = result.removed ? `, исключено из выдачи: ${result.removed}` : "";
  toast(`Готово: ${result.changed}${removed}`);
  await reloadList({ keepScroll: true });
  loadStats();
  discover.loadSmart();
  if (action.startsWith("tag-")) loadClouds();
}

// ---------- автодополнение тегов ----------

const SUGGESTION_CHUNK = 100; // столько строк добавляется за раз при прокрутке

const topTags = (prefix) => api(`/api/tags?limit=12&prefix=${encodeURIComponent(prefix)}`);

// Все теги текущей выдачи: после выбора тега остаются только встречающиеся вместе с ним.
const availableTags = (prefix) =>
  api(`/api/tags/available?${filterParams()}&prefix=${encodeURIComponent(prefix)}`);

/**
 * onPick получает имя тега; без выбранной подсказки Enter передаёт текст как есть.
 * browse — список открывается и без набранного текста и остаётся открытым после выбора.
 */
function attachSuggestions(input, { lastToken = false, browse = false, source = topTags, onPick }) {
  const box = el("ul", { className: browse ? "suggestions browse" : "suggestions", hidden: true });
  input.after(box);
  let found = [];
  let active = -1;
  let request = 0;
  let shown = 0;
  const current = () => (lastToken ? input.value.split(/[\s|]/).pop() : input.value.trim())
    .replace(/^-/, "");
  const close = () => {
    request += 1; // ответ, который ещё в пути, не должен открыть список снова
    box.hidden = true;
    found = [];
    active = -1;
  };
  const row = (tag, index) => el("li", {
    className: index === active ? "selected" : "",
    onmousedown: (event) => { event.preventDefault(); pick(tag.name); },
  }, el("span", {}, tag.display), el("small", { className: "muted" }, String(tag.count)));
  const grow = (count) => {
    const next = found.slice(shown, count);
    box.append(...next.map((tag, offset) => row(tag, shown + offset)));
    shown += next.length;
  };
  const draw = () => {
    const scroll = box.scrollTop;
    const count = Math.max(shown, active + 1, SUGGESTION_CHUNK);
    box.replaceChildren();
    shown = 0;
    grow(count);
    box.scrollTop = scroll;
    box.hidden = !found.length;
    box.querySelector(".selected")?.scrollIntoView({ block: "nearest" });
  };
  const load = async () => {
    const prefix = current();
    if (!prefix && !browse) {
      close();
      return;
    }
    request += 1;
    const mine = request;
    const data = await source(prefix);
    if (mine !== request) return;
    found = data.tags;
    active = -1;
    shown = 0;
    box.replaceChildren();
    box.scrollTop = 0;
    draw();
  };
  const pick = (name) => {
    close();
    if (lastToken) {
      const typed = current();
      onPick(input.value.slice(0, input.value.length - typed.length) + name);
    } else {
      onPick(name);
    }
    if (browse && document.activeElement === input) load();
  };
  // Щелчок по полосе прокрутки не должен уводить фокус из поля и закрывать список.
  box.addEventListener("mousedown", (event) => event.preventDefault());
  box.addEventListener("scroll", () => {
    if (box.scrollTop + box.clientHeight >= box.scrollHeight - 100) {
      grow(shown + SUGGESTION_CHUNK);
    }
  });
  input.addEventListener("input", load);
  if (browse) {
    input.addEventListener("focus", load);
    input.addEventListener("click", () => { if (box.hidden) load(); });
  }
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!found.length) {
        if (browse) load();
        return;
      }
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      active = (active + 1 + step + found.length + 1) % (found.length + 1) - 1;
      draw();
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (active >= 0) {
        pick(found[active].name);
      } else if (input.value.trim()) {
        const text = input.value.trim();
        close();
        onPick(text);
        if (browse) load();
      }
    } else if (event.key === "Escape" && !box.hidden) {
      event.preventDefault(); // иначе вместе со списком закроется и диалог
      event.stopPropagation();
      close();
    }
  });
  input.addEventListener("blur", close);
}

// ---------- панель фильтров ----------

const queryTokens = () => (state.params.get("q") || "").split(/\s+/).filter(Boolean);

function addQueryTokens(text) {
  const added = text.toLowerCase().split(/\s+/).filter(Boolean);
  const bare = (token) => token.replace(/^-/, "");
  const kept = queryTokens().filter((token) => !added.some((a) => bare(a) === bare(token)));
  applyFilters({ q: [...kept, ...added].join(" ") });
}

function renderChips() {
  const tokens = queryTokens();
  const change = (index, token) => {
    const next = [...tokens];
    if (token) next[index] = token;
    else next.splice(index, 1);
    applyFilters({ q: next.join(" ") });
  };
  $("#chips").replaceChildren(...tokens.map((token, index) => {
    const negated = token.length > 1 && token.startsWith("-");
    return el("span", { className: negated ? "chip negated" : "chip" },
      el("button", {
        title: negated ? "Исключается. Щелчок — включить" : "Включается. Щелчок — исключить",
        onclick: () => change(index, negated ? token.slice(1) : `-${token}`),
      }, token),
      el("button", { title: "Убрать", onclick: () => change(index, "") }, "×"));
  }));
}

function levelBoxes(container, selected, onChange) {
  container.replaceChildren(...[1, 2, 3, 4, 5].map((level) => el("label", { className: `l${level}` },
    el("input", {
      type: "checkbox",
      checked: selected.includes(level),
      onchange: () => onChange([...container.querySelectorAll("input")]
        .flatMap((box, index) => (box.checked ? [index + 1] : []))),
    }),
    String(level))));
}

function buildSlider(box) {
  const name = box.dataset.range;
  const make = (value) => el("input", { type: "range", min: 0, max: 100, step: 1, value });
  const low = make(0);
  const high = make(100);
  const label = el("span", { className: "value" });
  const show = () => {
    const [a, b] = [Number(low.value), Number(high.value)].sort((x, y) => x - y);
    label.textContent = `${a} – ${b}`;
    return [a, b];
  };
  const commit = () => {
    const [a, b] = show();
    applyFilters({ [`${name}_min`]: a > 0 ? a : "", [`${name}_max`]: b < 100 ? b : "" });
  };
  for (const input of [low, high]) {
    input.addEventListener("input", show);
    input.addEventListener("change", commit);
  }
  box.replaceChildren(el("div", { className: "track" }), low, high, label);
  box.sync = () => {
    low.value = state.params.get(`${name}_min`) || 0;
    high.value = state.params.get(`${name}_max`) || 100;
    show();
  };
}

function syncControls() {
  renderChips();
  const levels = (state.params.get("levels") || "").split(",").map(Number);
  levelBoxes($("#levels"), levels, (chosen) => applyFilters({ levels: chosen.join(",") }));
  $$(".dual").forEach((box) => box.sync());
  if (["lines", "tone", "subject"].some((n) => state.params.get(`${n}_min`)
      || state.params.get(`${n}_max`))) $("#axis-ranges").open = true;
  $$("[data-filter]").forEach((box) => {
    box.checked = Boolean(state.params.get(box.dataset.filter));
  });
  $("#kind").value = state.params.get("kind") || "";
  $("#stars").value = state.params.get("stars") || "";
  $("#sort option[value=taste]").hidden = !recommending() && sortName() !== "taste";
  $("#sort").value = sortName();
  $("#order").textContent = sortOrder() === "asc" ? "↑" : "↓";
  $("#order").hidden = sortName() === "random";
  $("#reshuffle").hidden = sortName() !== "random";
  syncNav();
  renderCollections();
  renderClouds();
  renderUnlabeled();
  renderSuggest();
  discover.renderSmart();
}

// ---------- облака тегов ----------

const draft = { id: null, tags: [] };

const activeCloud = () => state.clouds.find((c) => String(c.id) === state.params.get("cloud"));

async function loadClouds() {
  state.clouds = (await api("/api/clouds")).clouds;
  renderClouds();
  if (list) refreshTiles(); // подписи «3/5» зависят от числа тегов облака
}

function renderClouds() {
  const current = activeCloud();
  $("#clouds").replaceChildren(...state.clouds.map((c) => el("li", {},
    el("button", {
      className: c === current ? "pick active" : "pick",
      title: c.tags.join(", "),
      onclick: () => applyFilters({ cloud: c === current ? "" : c.id }),
    }, `${c.name} (${c.count})`),
    el("button", { title: "Изменить облако", onclick: () => openCloudDialog(c) }, "✎"),
    el("button", { title: "Удалить облако", onclick: () => deleteCloud(c) }, "×"))));
  $("#cloud-note").hidden = !current;
  $("#cloud-note").textContent = current
    ? `От 2 тегов из набора, сначала с большим числом совпадений: ${current.tags.join(", ")}` : "";
}

function renderDraft() {
  $("#cloud-tags").replaceChildren(...draft.tags.map((name) => el("span", { className: "tag" },
    el("button", {
      title: "Убрать из облака",
      onclick: () => {
        draft.tags = draft.tags.filter((tag) => tag !== name);
        renderDraft();
      },
    }, `${name} ×`))));
}

/** Несколько тегов можно ввести через запятую; пробелы внутри имени становятся «_». */
function addDraftTags(text) {
  const names = text.toLowerCase().split(",")
    .map((part) => part.trim().split(/\s+/).join("_")).filter(Boolean);
  draft.tags = [...new Set([...draft.tags, ...names])];
  $("#cloud-tag").value = "";
  renderDraft();
}

function openCloudDialog(cloud = null) {
  Object.assign(draft, { id: cloud?.id ?? null, tags: [...(cloud?.tags ?? [])] });
  $("#cloud-title").textContent = cloud ? "Изменить облако" : "Новое облако";
  $("#cloud-name").value = cloud?.name ?? "";
  $("#cloud-tag").value = "";
  $("#cloud-error").hidden = true;
  renderDraft();
  $("#cloud-dialog").showModal();
}

async function saveCloud() {
  addDraftTags($("#cloud-tag").value); // набранный, но не подтверждённый тег тоже учитывается
  const body = { name: $("#cloud-name").value, tags: draft.tags };
  let id = draft.id;
  try {
    if (id === null) id = (await api("/api/clouds", { method: "POST", body })).id;
    else await api(`/api/clouds/${id}`, { method: "PUT", body });
  } catch (error) {
    $("#cloud-error").textContent = error.message; // всплывающее сообщение окно закрыло бы
    $("#cloud-error").hidden = false;
    return;
  }
  $("#cloud-dialog").close();
  await loadClouds();
  applyFilters({ cloud: id, unlabeled: "" });
}

async function deleteCloud(cloud) {
  if (!confirm(`Удалить облако «${cloud.name}»? Картинки и теги останутся.`)) return;
  await api(`/api/clouds/${cloud.id}`, { method: "DELETE" });
  const active = state.params.get("cloud") === String(cloud.id);
  await loadClouds();
  if (active) applyFilters({ cloud: "" });
}

function bindClouds() {
  $("#new-cloud").addEventListener("click", () => openCloudDialog());
  $("#cloud-save").addEventListener("click", saveCloud);
  $("#cloud-cancel").addEventListener("click", () => $("#cloud-dialog").close());
  attachSuggestions($("#cloud-tag"), { onPick: addDraftTags });
}

// ---------- инструменты референса ----------

// Меняется только показ в браузере: файлы не трогаются. Настройки действуют до перезагрузки.
const reference = { mirror: false, gray: false, grid: 0, tone: 0 };
const GRID_STEPS = [0, 3, 4, 6, 8]; // клеток по короткой стороне
const TONE_STEPS = [0, 2, 3, 4, 5];
const REF_IMAGES = ["#viewer-image", "#practice-image"];

function setReference(changes) {
  Object.assign(reference, changes);
  syncReference();
}

/** Новая картинка — чистые инструменты: зеркало, сетка, чёрно-белый режим и ступени тона. */
function resetReference() {
  setReference({ mirror: false, gray: false, grid: 0, tone: 0 });
}

const nextStep = (steps, value) => steps[(steps.indexOf(value) + 1) % steps.length];

const REF_KEYS = {
  KeyM: () => setReference({ mirror: !reference.mirror }),
  KeyG: () => setReference({ gray: !reference.gray }),
  KeyR: () => setReference({ grid: nextStep(GRID_STEPS, reference.grid) }),
  KeyT: () => setReference({ tone: nextStep(TONE_STEPS, reference.tone) }),
};

function buildRefTools(box) {
  const select = (key, steps) => el("select", {
    onchange: (event) => setReference({ [key]: Number(event.target.value) }),
  }, ...steps.map((step) => el("option", { value: step }, step ? String(step) : "нет")));
  const grid = select("grid", GRID_STEPS);
  const tone = select("tone", TONE_STEPS);
  const mirror = el("button", { onclick: REF_KEYS.KeyM }, "Отразить (M)");
  const gray = el("button", { onclick: REF_KEYS.KeyG }, "Ч/Б (G)");
  box.replaceChildren(mirror, gray,
    el("label", { title: "Клеток по короткой стороне" }, "Сетка (R) ", grid),
    el("label", { title: "Чёрно-белая картинка из нескольких тонов" }, "Тонов (T) ", tone));
  box.sync = () => {
    mirror.classList.toggle("active", reference.mirror);
    gray.classList.toggle("active", reference.gray);
    grid.value = reference.grid;
    tone.value = reference.tone;
  };
}

function drawGrid(image) {
  const overlay = image.parentElement.querySelector(".grid-overlay");
  const { naturalWidth: width, naturalHeight: height } = image;
  overlay.replaceChildren();
  if (!reference.grid || image.hidden || !image.hasAttribute("src") || !width) return;
  overlay.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const step = Math.min(width, height) / reference.grid;
  const line = (x1, y1, x2, y2) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", "line");
    Object.entries({ x1, y1, x2, y2 }).forEach(([key, value]) => node.setAttribute(key, value));
    overlay.append(node);
  };
  for (let x = step; x < width - 0.5; x += step) line(x, 0, x, height);
  for (let y = step; y < height - 0.5; y += step) line(0, y, width, y);
}

/** Прежняя сетка убирается сразу: новая появится, когда загрузится картинка. */
function showReference(image, src) {
  image.parentElement.querySelector(".grid-overlay").replaceChildren();
  if (src) image.src = src;
  else image.removeAttribute("src");
}

function syncReference() {
  if (reference.tone) {
    const values = Array.from({ length: reference.tone }, (_, i) => i / (reference.tone - 1));
    $$("#posterize feComponentTransfer > *")
      .forEach((node) => node.setAttribute("tableValues", values.join(" ")));
  }
  const gray = reference.gray || reference.tone ? "grayscale(1)" : "";
  const filter = reference.tone ? `${gray} url(#posterize)` : gray;
  for (const selector of REF_IMAGES) {
    const image = $(selector);
    image.style.filter = filter;
    image.parentElement.classList.toggle("mirrored", reference.mirror);
    drawGrid(image);
  }
  $$(".ref-tools").forEach((box) => box.sync());
}

function bindReference() {
  $$(".ref-tools").forEach(buildRefTools);
  for (const selector of REF_IMAGES) {
    $(selector).addEventListener("load", (event) => drawGrid(event.target));
  }
  // Колесо над панелью не должно масштабировать картинку.
  $(".ref-tools.floating").addEventListener("wheel", (event) => event.stopPropagation());
  syncReference();
}

// ---------- коллекции и статистика ----------

async function loadCollections() {
  state.collections = (await api("/api/collections")).collections;
  renderCollections();
  const chosen = state.params.get("suggest") || $("#batch-collection").value;
  $("#batch-collection").replaceChildren(
    ...state.collections.map((c) => el("option", { value: c.id }, c.name)));
  if (chosen) $("#batch-collection").value = chosen;
  renderSuggest();
}

const suggestedCollection = () =>
  state.collections.find((c) => String(c.id) === state.params.get("suggest"));

function renderSuggest() {
  const open = Boolean(state.params.get("suggest"));
  $("#suggest-box").hidden = !open;
  if (!open) return;
  const collection = suggestedCollection();
  $("#suggest-note").textContent = collection
    ? `Что ещё может подойти в «${collection.name}»: выше — ближе по тегам. Выдели нужное и `
      + "нажми «В коллекцию» (или отметь коллекцию в просмотре). Если пусто, в коллекции "
      + "меньше двух картинок или у них мало общих тегов."
    : "";
}

// Прочие фильтры сбрасываются: иначе они молча спрятали бы часть предложений.
function openSuggestions(collection) {
  const cleared = Object.fromEntries(FILTER_KEYS.map((key) => [key, ""]));
  applyFilters({ ...cleared, suggest: collection.id });
  $("#batch-collection").value = collection.id;
}

function renderCollections() {
  const current = state.params.get("collection");
  $("#collections").replaceChildren(...state.collections.map((c) => el("li", {},
    el("button", {
      className: String(c.id) === current ? "pick active" : "pick",
      onclick: () => applyFilters({ collection: String(c.id) === current ? "" : c.id }),
    }, `${c.name} (${c.count})`),
    el("button", { title: "Что ещё может подойти", onclick: () => openSuggestions(c) }, "✦"),
    el("button", { title: "Переименовать", onclick: () => renameCollection(c) }, "✎"),
    el("button", { title: "Удалить коллекцию", onclick: () => deleteCollection(c) }, "×"))));
}

async function createCollection(name) {
  const data = await api("/api/collections", { method: "POST", body: { name } });
  await loadCollections();
  return data.id;
}

async function renameCollection(collection) {
  const name = prompt("Новое имя коллекции", collection.name);
  if (!name) return;
  await api(`/api/collections/${collection.id}`, { method: "PATCH", body: { name } });
  loadCollections();
}

async function deleteCollection(collection) {
  if (!confirm(`Удалить коллекцию «${collection.name}»? Картинки останутся.`)) return;
  await api(`/api/collections/${collection.id}`, { method: "DELETE" });
  await loadCollections();
  const used = ["collection", "suggest"]
    .filter((key) => state.params.get(key) === String(collection.id));
  if (used.length) applyFilters(Object.fromEntries(used.map((key) => [key, ""])));
  discover.loadSmart();
}

function renderUnlabeled() {
  const open = Boolean(state.params.get("unlabeled"));
  const count = state.unlabeled || 0;
  $("#unlabeled-box").hidden = !open && count === 0;
  $("#unlabeled-note").hidden = !open;
  $("#unlabeled").classList.toggle("active", open);
  $("#unlabeled").textContent = open ? "← Вернуться в галерею" : `Неразмеченные (${count})`;
}

// У неразмеченных нет тегов и сложности: прежние фильтры спрятали бы всю категорию.
function toggleUnlabeled() {
  const open = Boolean(state.params.get("unlabeled"));
  const cleared = Object.fromEntries(FILTER_KEYS.map((key) => [key, ""]));
  applyFilters({ ...cleared, unlabeled: open ? "" : "1" });
}

async function loadStats() {
  const stats = await api("/api/stats");
  state.unlabeled = stats.unlabeled;
  renderUnlabeled();
  $("#stats").textContent = `Всего ${stats.images}, оценено сложностью ${stats.scored}. `
    + `Со звёздами ${stats.starred}, нарисовано ${stats.drawn}, скрыто ${stats.hidden}. `
    + `Оценок сложности ${stats.rated}.`;
  return stats;
}

// ---------- просмотр ----------

const viewer = { source: null, index: 0, card: null, back: null, token: 0, dirty: false };
const zoom = { scale: 1, x: 0, y: 0 };

function applyZoom() {
  const layer = $("#viewer-zoom");
  layer.style.transform = `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})`;
  layer.style.setProperty("--grid-width", `${1 / zoom.scale}px`); // толщина линий не растёт
}

function resetZoom() {
  Object.assign(zoom, { scale: 1, x: 0, y: 0 });
  applyZoom();
}

function wheelZoom(event) {
  event.preventDefault();
  const box = $("#viewer-stage").getBoundingClientRect();
  const [cx, cy] = [event.clientX - box.left, event.clientY - box.top];
  const scale = Math.min(20, Math.max(1, zoom.scale * Math.exp(-event.deltaY * 0.0015)));
  const ratio = scale / zoom.scale;
  zoom.x = scale === 1 ? 0 : cx - (cx - zoom.x) * ratio;
  zoom.y = scale === 1 ? 0 : cy - (cy - zoom.y) * ratio;
  zoom.scale = scale;
  applyZoom();
}

function startPan(down) {
  if (down.button !== 0 || down.target.tagName !== "IMG") return;
  const start = { x: down.clientX - zoom.x, y: down.clientY - zoom.y };
  const move = (event) => {
    zoom.x = event.clientX - start.x;
    zoom.y = event.clientY - start.y;
    applyZoom();
  };
  const up = () => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
}

function openViewer(source, index) {
  Object.assign(viewer, { source, back: null, dirty: false });
  $("#viewer").hidden = false;
  showAt(index);
}

async function showAt(index) {
  if (index < 0 || index >= viewer.source.total) return;
  viewer.index = index;
  viewer.token += 1;
  const token = viewer.token;
  const item = await viewer.source.get(index);
  if (token !== viewer.token || !item) return;
  viewer.card = null;
  resetZoom();
  resetReference();
  showReference($("#viewer-image"), `/api/images/${item.id}/file`);
  $("#viewer-position").textContent = `${index + 1} / ${viewer.source.total}`;
  $("#panel").replaceChildren();
  const card = await api(`/api/images/${item.id}`);
  if (token !== viewer.token) return;
  viewer.card = card;
  renderPanel();
}

function closeViewer() {
  $("#viewer").hidden = true;
  showReference($("#viewer-image"), "");
  viewer.token += 1;
  viewer.card = null;
  if (viewer.dirty) {
    reloadList({ keepScroll: true });
    loadStats();
    loadCollections();
    loadClouds();
    discover.loadSmart();
  }
}

/** Обновляет значки плитки без перезагрузки списка: соседи в просмотре не смещаются. */
function patchItem(id, changes) {
  for (const page of list.pages.values()) {
    if (!Array.isArray(page)) continue;
    for (const item of page) {
      if (item.id === id) Object.assign(item, changes);
    }
  }
  refreshTiles();
}

function replaceCard(card) {
  viewer.dirty = true;
  if (card.removed) {
    toast("Картинка исключена из выдачи");
    closeViewer();
    return;
  }
  if (viewer.card?.id !== card.id) return;
  viewer.card = card;
  renderPanel();
}

async function editTag(method, path, name) {
  const id = viewer.card.id;
  const url = `/api/images/${id}/${path}`;
  const card = method === "POST"
    ? await api(url, { method, body: { name } })
    : await api(`${url}?name=${encodeURIComponent(name)}`, { method });
  replaceCard(card);
}

async function setFlags(changes) {
  const card = viewer.card;
  if (!card) return;
  card.flags = await api(`/api/images/${card.id}/flags`, { method: "PUT", body: changes });
  viewer.dirty = true;
  patchItem(card.id, { flags: card.flags });
  if (viewer.card === card) renderPanel();
}

const toggleFlag = (name) => viewer.card && setFlags({ [name]: !viewer.card.flags[name] });

/** Повторное нажатие той же звезды снимает оценку. */
async function setStars(stars) {
  const card = viewer.card;
  if (!card) return;
  const next = card.flags.stars === stars ? 0 : stars;
  await setFlags({ stars: next });
  toast(next ? `Звёзды: ${next}` : "Оценка «нравится» снята");
  if (viewer.card !== card) return;
  // Объяснение «может понравиться» зависит от всех оценок.
  card.taste = (await api(`/api/images/${card.id}`)).taste;
  if (viewer.card === card) renderPanel();
}

async function putRating(id, value) {
  return api(`/api/images/${id}/rating`, { method: "PUT", body: { value } });
}

async function rateCurrent(value) {
  const card = viewer.card;
  if (!card) return;
  // Повторное нажатие той же кнопки снимает оценку.
  const next = card.rating === value ? null : value;
  const result = await putRating(card.id, next);
  card.rating = result.rating;
  viewer.dirty = true;
  toast(`${next ? `Оценка ${next}` : "Оценка снята"}. Всего оценок: ${result.total}`);
  if (viewer.card === card) renderPanel();
}

async function toggleCollection(collection, add) {
  const id = viewer.card.id;
  await api("/api/batch/collection", {
    method: "POST",
    body: { ids: [id], collection_id: collection, action: add ? "add" : "remove" },
  });
  viewer.dirty = true;
  await loadCollections();
  replaceCard(await api(`/api/images/${id}`));
}

const similarTitle = (item) => (item.shared
  ? `Общее: ${item.shared.join(", ")}` : `отличие ${item.distance}`);

async function showSimilar(kind) {
  const card = viewer.card;
  const data = await api(`/api/images/${card.id}/${kind}`);
  if (viewer.card !== card) return;
  if (!data.items.length) {
    toast("Похожих не нашлось");
    return;
  }
  const items = data.items;
  const open = (index) => {
    viewer.back ||= { source: viewer.source, index: viewer.index };
    viewer.source = { total: items.length, get: async (i) => items[i] };
    showAt(index);
  };
  $("#similar").replaceChildren(...items.map((item, index) => el("button", {
    title: similarTitle(item), onclick: () => open(index),
  }, el("img", { src: item.thumb, alt: "" }))));
}

function backToList() {
  const { source, index } = viewer.back;
  viewer.source = source;
  viewer.back = null;
  showAt(index);
}

function actionRow(card) {
  const flag = (name, label) => el("button", {
    className: card.flags[name] ? "active" : "", onclick: () => toggleFlag(name),
  }, label);
  return [
    viewer.back ? el("div", { className: "row" },
      el("button", { onclick: backToList }, "← к выдаче")) : null,
    el("div", { className: "row stars", title: "Shift+1…5; F — сразу 5 звёзд" },
      "Нравится:",
      ...[1, 2, 3, 4, 5].map((value) => el("button", {
        className: card.flags.stars >= value ? "on" : "",
        ariaLabel: `звёзд: ${value}`,
        onclick: () => setStars(value),
      }, card.flags.stars >= value ? "★" : "☆"))),
    el("div", { className: "row" },
      flag("drawn", "✓ Нарисовал (D)"), flag("hidden", "Скрыть (H)")),
    el("div", { className: "row" },
      "Сложность:",
      ...[1, 2, 3].map((value) => el("button", {
        className: card.rating === value ? "active" : "", onclick: () => rateCurrent(value),
      }, ["1 легко", "2 средне", "3 сложно"][value - 1]))),
    el("div", { className: "row" },
      el("button", {
        onclick: () => api(`/api/open/${card.id}`, { method: "POST" }),
      }, "Открыть в Проводнике"),
      el("button", { onclick: () => showSimilar("similar-tags") }, "Похожие по тегам"),
      el("button", { onclick: () => showSimilar("similar") }, "Похожие по виду")),
    el("div", { id: "similar", className: "similar" }),
    card.missing ? el("p", { className: "warning" }, "Файл не найден на диске: запусти scan.") : null,
  ];
}

function meter(label, share, kind = "") {
  const fill = el("div");
  fill.style.width = `${Math.round(Math.min(1, share) * 100)}%`;
  return el("div", { className: "bar-line" },
    el("span", {}, label), el("div", { className: `meter ${kind}` }, fill));
}

function difficultySection(difficulty) {
  if (!difficulty) {
    return [el("h3", {}, "Сложность"), el("p", { className: "muted" }, "Не оценена")];
  }
  const strongest = Math.max(0.001, ...difficulty.reasons.map((r) => Math.abs(r.effect)));
  const kind = { photo: " · фото", pixel_art: " · пиксель-арт" }[difficulty.kind] || "";
  return [
    el("h3", {}, `Сложность ${Math.round(difficulty.score)} · уровень ${difficulty.level}${kind}`),
    ...Object.entries(AXES).map(([axis, label]) =>
      meter(`${label} ${Math.round(difficulty[axis])}`, difficulty[axis] / 100)),
    el("h3", {}, "Почему так (красное — сложнее, зелёное — проще)"),
    ...difficulty.reasons.map((r) => meter(r.text, Math.abs(r.effect) / strongest,
      r.effect > 0 ? "harder" : "easier")),
  ];
}

function tasteSection(card) {
  if (!card.taste.length) return [];
  return [
    el("h3", {}, "Почему может понравиться"),
    el("ul", { className: "reasons" }, ...card.taste.map((reason) => el("li", {},
      `${reason.display} — у ${reason.images} из ${reason.samples} любимых, в `
      + `${reason.ratio < 10 ? reason.ratio.toFixed(1) : Math.round(reason.ratio)}× `
      + "чаще обычного"))),
  ];
}

function tagChip(tag) {
  const score = tag.score === null ? "" : ` ${tag.score.toFixed(2)}`;
  return el("span", { className: tag.source === "manual" ? "tag manual" : "tag" },
    el("button", {
      title: "Добавить в фильтр",
      onclick: () => {
        closeViewer();
        addQueryTokens(tag.name);
      },
    }, tag.display, el("small", {}, score)),
    tag.category === "rating" ? null : el("button", {
      title: "Убрать тег", onclick: () => editTag("DELETE", "tags", tag.name),
    }, "×"));
}

function tagSections(card) {
  const input = el("input", { type: "text", autocomplete: "off", placeholder: "добавить тег" });
  const wrapper = el("div", { className: "autocomplete" }, input);
  attachSuggestions(input, { onPick: (name) => editTag("POST", "tags", name) });
  const groups = Object.entries(CATEGORIES).flatMap(([category, title]) => {
    const found = card.tags.filter((tag) => (tag.source === "manual"
      ? category === "manual" : tag.category === category));
    return found.length
      ? [el("h3", {}, title), el("div", { className: "row" }, ...found.map(tagChip))] : [];
  });
  const blocked = card.blocked.length ? [
    el("h3", {}, "Убранные теги (щелчок — вернуть)"),
    el("div", { className: "row" }, ...card.blocked.map((name) => el("button", {
      onclick: () => editTag("DELETE", "blocks", name),
    }, name))),
  ] : [];
  return [...groups, wrapper, ...blocked];
}

function collectionSection(card) {
  const input = el("input", { type: "text", placeholder: "новая коллекция", maxLength: 100 });
  input.addEventListener("keydown", async (event) => {
    if (event.key !== "Enter" || !input.value.trim()) return;
    await toggleCollection(await createCollection(input.value), true);
  });
  return [
    el("h3", {}, "Коллекции"),
    ...state.collections.map((c) => el("label", { className: "row" },
      el("input", {
        type: "checkbox",
        checked: card.collections.includes(c.id),
        onchange: (event) => toggleCollection(c.id, event.target.checked),
      }),
      c.name)),
    input,
  ];
}

function infoSection(card) {
  const date = new Date(card.mtime * 1000).toLocaleString("ru");
  const megabytes = (card.size / 1048576).toFixed(2);
  return [
    el("h3", {}, "Заметка"),
    el("textarea", {
      value: card.flags.note,
      maxLength: 4000,
      onchange: (event) => setFlags({ note: event.target.value }),
    }),
    el("h3", {}, "Файл"),
    el("div", {}, `${card.width}×${card.height} ${card.format || ""}, ${megabytes} МБ, ${date}`),
    ...card.paths.map((path) => el("div", { className: "path muted" }, path)),
    el("details", {}, el("summary", {}, "Метрики"),
      ...Object.entries(card.metrics).map(([name, value]) =>
        el("div", { className: "muted" }, `${name}: ${Number(value.toFixed(4))}`))),
  ];
}

function renderPanel() {
  const card = viewer.card;
  if (!card) return;
  const panel = $("#panel");
  const scroll = panel.scrollTop;
  const similar = $("#similar");
  const kept = similar && panel.dataset.id === String(card.id) ? [...similar.childNodes] : [];
  panel.dataset.id = card.id;
  panel.replaceChildren(...[
    ...actionRow(card), ...tasteSection(card), ...difficultySection(card.difficulty),
    ...tagSections(card),
    ...collectionSection(card), ...infoSection(card),
  ].filter(Boolean));
  $("#similar").replaceChildren(...kept);
  panel.scrollTop = scroll;
}

// ---------- калибровка ----------

const calibration = { queue: [], position: 0, seen: new Set(), loading: null, poll: 0 };

async function fillQueue() {
  calibration.loading ||= api("/api/rate-suggest?count=20").then((data) => {
    const fresh = data.ids.filter((id) => !calibration.seen.has(id));
    fresh.forEach((id) => calibration.seen.add(id));
    calibration.queue.push(...fresh);
  }).finally(() => { calibration.loading = null; });
  return calibration.loading;
}

function showRated(stats) {
  $("#calibrate-count").textContent = `Оценок: ${stats.rated} из ${stats.min_ratings} нужных`;
}

async function showCalibration() {
  const left = calibration.queue.length - calibration.position;
  if (left <= 0) {
    $("#calibrate-image").removeAttribute("src");
    await fillQueue();
  } else if (left < 5) {
    fillQueue();
  }
  const id = calibration.queue[calibration.position];
  if (id) $("#calibrate-image").src = `/api/images/${id}/file`;
  else toast("Больше предложить нечего: проверь, что запускался gallery difficulty");
}

let ratingBusy = false;

async function calibrationRate(value) {
  const id = calibration.queue[calibration.position];
  if (!id || ratingBusy) return;
  ratingBusy = true;
  try {
    const result = await putRating(id, value);
    $("#calibrate-count").textContent = $("#calibrate-count").textContent
      .replace(/\d+/, result.total);
    calibration.position += 1;
    await showCalibration();
  } finally {
    ratingBusy = false;
  }
}

function calibrationStep(step) {
  const next = calibration.position + step;
  if (next < 0 || next > calibration.queue.length) return;
  calibration.position = next;
  showCalibration();
}

async function openCalibration() {
  $("#calibrate-report").hidden = true;
  showRated(await loadStats());
  await showCalibration();
}

function reportLines(data) {
  const report = data.report;
  if (!report.enough) {
    return [el("p", {}, `Мало оценок: ${report.count}, нужно не меньше ${report.required}.`)];
  }
  const weights = Object.entries(report.weights)
    .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 12);
  return [
    el("p", {}, `Оценок: ${report.count}; alpha: ${report.alpha}`),
    el("p", {}, `Spearman стартовой формулы: ${report.before.toFixed(3)}`),
    el("p", {}, `Spearman после калибровки: ${report.after.toFixed(3)}`),
    el("p", {}, report.saved
      ? `Веса сохранены, оценки пересчитаны: ${data.recalculated.scored}.`
      : "Лучше не стало: веса не сохранены."),
    el("table", {}, ...weights.map(([name, weight]) => el("tr", {},
      el("td", {}, (weight >= 0 ? "+" : "") + weight.toFixed(3)), el("td", {}, name)))),
  ];
}

function showReport(children) {
  const box = $("#calibrate-report");
  box.replaceChildren(...children,
    el("button", { onclick: () => { box.hidden = true; } }, "Закрыть отчёт"));
  box.hidden = false;
}

async function runCalibration() {
  try {
    await api("/api/calibrate", { method: "POST" });
  } catch (error) {
    if (error.status !== 409) throw error; // уже идёт — просто ждём результат
  }
  $("#calibrate-run").disabled = true;
  toast("Калибровка запущена");
  pollCalibration();
}

async function pollCalibration() {
  clearTimeout(calibration.poll);
  const data = await api("/api/calibrate");
  if (data.state === "running") {
    calibration.poll = setTimeout(pollCalibration, 1000);
    return;
  }
  $("#calibrate-run").disabled = false;
  if (data.state === "error") showReport([el("p", { className: "warning" }, data.error)]);
  if (data.state === "done") {
    showRated(await loadStats());
    showReport(reportLines(data));
    if (data.report.saved) reloadList({ keepScroll: true });
  }
}

// ---------- практика ----------

const practice = {
  ids: [], position: 0, seconds: 0, left: 0, timer: 0, levels: [1, 2], theme: "", token: 0,
};
const PRACTICE_LIMIT = 500;

// Тема — «любой из тегов». Свои темы заводятся облаками тегов (там нужно от 2 совпадений).
const THEMES = [
  ["standing", "Стоя", "standing"],
  ["sitting", "Сидя и на корточках", "sitting|kneeling|squatting|wariza|seiza|indian_style"],
  ["lying", "Лёжа", "lying|on_back|on_stomach|on_side"],
  ["motion", "Движение", "running|jumping|walking|fighting_stance|dancing|flying"],
  ["angles", "Ракурсы", "from_above|from_below|from_behind|from_side|dutch_angle|foreshortening"],
  ["hands", "Руки и жесты", "v|pointing|waving|thumbs_up|clenched_hand|outstretched_arm|"
    + "outstretched_hand|hands_on_own_hips|crossed_arms|own_hands_together|heart_hands"],
  ["faces", "Эмоции", "angry|crying|surprised|laughing|embarrassed|pout|frown"],
  ["portrait", "Портреты", "portrait|close-up"],
  ["full", "Фигура в полный рост", "full_body"],
  ["clothes", "Одежда", "school_uniform|dress|japanese_clothes|armor|hoodie|jacket|maid"],
  ["chibi", "Чиби", "chibi"],
];

function renderThemes() {
  const option = ([value, label]) => el("option", { value }, label);
  const own = state.clouds.map((c) => [`cloud:${c.id}`, c.name]);
  $("#practice-theme").replaceChildren(...[
    option(["", "любая"]),
    el("optgroup", { label: "Темы" }, ...THEMES.map(option)),
    own.length ? el("optgroup", { label: "Мои облака" }, ...own.map(option)) : null,
  ].filter(Boolean));
  const known = [...THEMES, ...own].some(([value]) => value === practice.theme);
  if (!known) practice.theme = ""; // облако удалено или тема переименована
  $("#practice-theme").value = practice.theme;
}

function applyTheme(params) {
  if (practice.theme.startsWith("cloud:")) {
    params.set("cloud", practice.theme.slice("cloud:".length));
  } else {
    const tags = THEMES.find(([value]) => value === practice.theme)?.[2];
    if (tags) params.set("q", [params.get("q"), tags].filter(Boolean).join(" "));
  }
  // В практике порядок всегда случайный, а не по числу совпадений с облаком.
  if (params.has("cloud")) params.set("cloud_ranked", "0");
}

function practiceParams() {
  const params = filterParams();
  // Неразмеченные в практику не попадают, даже когда открыта их категория.
  for (const key of ["levels", "diff_min", "diff_max", "unlabeled", "suggest"]) {
    params.delete(key);
  }
  if (practice.levels.length) params.set("levels", practice.levels.join(","));
  params.set("hide_drawn", "1");
  params.delete("show_hidden");
  params.set("sort", "random");
  params.set("seed", Math.floor(Math.random() * 1e9));
  applyTheme(params);
  return params;
}

async function openPractice() {
  const saved = JSON.parse(localStorage.getItem("practice") || "null");
  if (saved) Object.assign(practice, saved);
  levelBoxes($("#practice-levels"), practice.levels, (levels) => {
    practice.levels = levels;
    savePractice();
    loadPractice();
  });
  $("#practice-timer").value = practice.seconds;
  await loadClouds();
  renderThemes();
  await loadPractice();
}

function savePractice() {
  localStorage.setItem("practice",
    JSON.stringify({
      levels: practice.levels, seconds: practice.seconds, theme: practice.theme,
    }));
}

async function loadPractice() {
  practice.token += 1;
  const token = practice.token;
  const data = await api(`/api/image-ids?${practiceParams()}&start=0&end=${PRACTICE_LIMIT}`);
  if (token !== practice.token) return;
  practice.ids = data.ids;
  practice.position = 0;
  showPractice();
}

function showPractice() {
  const id = practice.ids[practice.position];
  $("#practice-empty").hidden = Boolean(id);
  $("#practice-image").hidden = !id;
  resetReference();
  showReference($("#practice-image"), id ? `/api/images/${id}/file` : "");
  const found = practice.ids.length;
  const count = found < PRACTICE_LIMIT ? found : `${PRACTICE_LIMIT}+`;
  $("#practice-info").textContent = id
    ? `В подборке: ${count}. Действуют и фильтры галереи` : "";
  startTimer(Boolean(id));
}

function startTimer(active) {
  clearInterval(practice.timer);
  practice.left = practice.seconds;
  const draw = () => {
    const clock = $("#practice-clock");
    clock.classList.toggle("over", practice.left <= 0);
    const minutes = Math.floor(Math.max(0, practice.left) / 60);
    const seconds = String(Math.max(0, practice.left) % 60).padStart(2, "0");
    clock.textContent = practice.seconds && active
      ? (practice.left > 0 ? `${minutes}:${seconds}` : "Время вышло") : "";
  };
  draw();
  if (!practice.seconds || !active) return;
  practice.timer = setInterval(() => {
    practice.left -= 1;
    draw();
    if (practice.left <= 0) clearInterval(practice.timer);
  }, 1000);
}

let practiceBusy = false;

async function practiceAction(action) {
  const id = practice.ids[practice.position];
  if (!id || practiceBusy) return;
  practiceBusy = true;
  try {
    if (action === "drawn") {
      await api(`/api/images/${id}/flags`, { method: "PUT", body: { drawn: true } });
    } else if (action === "hard") {
      await putRating(id, 3);
    }
    practice.position += 1;
    if (practice.position >= practice.ids.length) await loadPractice();
    else showPractice();
  } finally {
    practiceBusy = false;
  }
}

// ---------- режимы и клавиатура ----------

const currentMode = () => state.params.get("mode") || "gallery";

/** Подсвечивает нынешнюю страницу; «Мне может понравиться» — часть галереи, но со своей кнопкой. */
function syncNav() {
  const mode = currentMode();
  const recommend = mode === "gallery" && recommending();
  $$("nav button[data-mode]").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode && !recommend);
  });
  $("#recommend").classList.toggle("active", recommend);
}

function setMode(mode) {
  const previous = currentMode();
  setParam("mode", mode === "gallery" ? "" : mode);
  writeUrl();
  syncNav();
  $("#characters").hidden = mode !== "characters";
  $("#taste").hidden = mode !== "taste";
  $("#calibrate").hidden = mode !== "calibrate";
  $("#practice").hidden = mode !== "practice";
  if (mode !== "practice") clearInterval(practice.timer);
  if (mode === "calibrate") openCalibration();
  if (mode === "practice") openPractice();
  if (mode === "characters") discover.openCharacters();
  if (mode === "taste") discover.openTaste();
  if (mode === "gallery" && previous !== "gallery") {
    reloadList({ keepScroll: true });
    loadStats();
  }
}

const isTyping = (target) => target.matches("textarea, select")
  || (target.matches("input") && !["checkbox", "range"].includes(target.type));

// Буквы берутся по клавише (event.code), поэтому работают и в русской раскладке.
const KEYS = {
  viewer: {
    ArrowLeft: () => showAt(viewer.index - 1),
    ArrowRight: () => showAt(viewer.index + 1),
    Digit1: () => rateCurrent(1), Digit2: () => rateCurrent(2), Digit3: () => rateCurrent(3),
    Numpad1: () => rateCurrent(1), Numpad2: () => rateCurrent(2), Numpad3: () => rateCurrent(3),
    KeyF: () => setStars(5),
    KeyD: () => toggleFlag("drawn"),
    KeyH: () => toggleFlag("hidden"),
    ...REF_KEYS,
    Escape: closeViewer,
  },
  calibrate: {
    Digit1: () => calibrationRate(1), Digit2: () => calibrationRate(2),
    Digit3: () => calibrationRate(3), Numpad1: () => calibrationRate(1),
    Numpad2: () => calibrationRate(2), Numpad3: () => calibrationRate(3),
    ArrowLeft: () => calibrationStep(-1),
    ArrowRight: () => calibrationStep(1),
    Escape: () => setMode("gallery"),
  },
  practice: {
    KeyD: () => practiceAction("drawn"),
    ArrowRight: () => practiceAction("skip"),
    Digit3: () => practiceAction("hard"), Numpad3: () => practiceAction("hard"),
    ...REF_KEYS,
    Escape: () => setMode("gallery"),
  },
  characters: { Escape: () => setMode("gallery") },
  taste: { Escape: () => setMode("gallery") },
  gallery: { Escape: clearSelection },
};

function onKey(event) {
  if ($("#cloud-dialog").open) return; // в диалоге работают только его клавиши
  if (starMenu && event.code === "Escape") {
    closeStarMenu();
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey || event.repeat && event.code !== "ArrowRight"
      && event.code !== "ArrowLeft") return;
  if (isTyping(event.target)) {
    if (event.code === "Escape") event.target.blur();
    return;
  }
  const scope = !$("#viewer").hidden ? "viewer" : currentMode();
  // Shift+1…5 в просмотре — звёзды; без Shift цифры остаются оценкой сложности.
  const star = scope === "viewer" && event.shiftKey && /^Digit([1-5])$/.exec(event.code);
  const handler = star ? () => setStars(Number(star[1])) : KEYS[scope]?.[event.code];
  if (!handler) return;
  event.preventDefault();
  handler();
}

// ---------- обновление коллекции ----------

const STEP_NAMES = {
  scan: "поиск файлов", thumbs: "превью", metrics: "метрики",
  tag: "теги", difficulty: "сложность",
};
const update = { timer: 0, running: false };

function updateText(data) {
  if (!data.step) return "Запуск…";
  const count = data.target ? ` ${data.done} из ${data.target}` : "";
  return `${data.index + 1}/${data.plan.length}: ${STEP_NAMES[data.step]}${count}`;
}

function updateSummary(data) {
  const found = data.steps?.find((s) => s.name === "scan")?.counters || {};
  const errors = (data.steps || []).reduce((sum, s) => sum + (s.counters.errors || 0), 0);
  return `Обновлено: новых ${found.new || 0}, перенесено ${found.moved || 0}, `
    + `изменено ${found.modified || 0}, пропало ${found.missing || 0}, ошибок файлов ${errors}`;
}

async function pollUpdate() {
  clearTimeout(update.timer);
  let data;
  try {
    data = await api("/api/update");
  } catch {
    update.timer = setTimeout(pollUpdate, 5000); // сервер мог не ответить во время записи
    return;
  }
  if (data.state === "running") {
    update.running = true;
    $("#update").disabled = true;
    $("#update-status").textContent = updateText(data);
    update.timer = setTimeout(pollUpdate, 2000);
    return;
  }
  $("#update").disabled = false;
  $("#update-status").textContent = "";
  if (!update.running) return; // о прошлом обновлении не напоминаем
  update.running = false;
  if (data.state === "error") toast(`Обновление: ${data.error}`, true);
  else toast(updateSummary(data));
  await Promise.all([reloadList({ keepScroll: true }), loadCollections(), loadClouds(),
    loadStats(), discover.loadSmart()]);
}

async function startUpdate() {
  if (!window.confirm("Найти изменения в папках и обработать новые картинки? "
    + "Если новых много, это надолго.")) return;
  try {
    await api("/api/update", { method: "POST" });
  } catch (error) {
    if (error.status !== 409) { // 409 — уже идёт, просто показываем ход
      toast(error.message, true);
      return;
    }
  }
  update.running = true;
  $("#update").disabled = true;
  pollUpdate();
}

// ---------- запуск ----------

const discover = createDiscover({
  $, el, api, toast, state, filterKeys: FILTER_KEYS, applyFilters, setMode,
});

function bindHeader() {
  $$("nav button[data-mode]").forEach((b) => b.addEventListener("click", () => {
    const leaving = b.dataset.mode === "gallery" && recommending();
    setMode(b.dataset.mode);
    // «Галерея» из режима «может понравиться» — обычная галерея: режим и его «без оценки» снимаются.
    if (leaving) applyFilters({ recommend: "", stars: "", sort: "", order: "", seed: "" });
  }));
  // Оверлеи начинаются под шапкой: её высота зависит от ширины окна.
  new ResizeObserver(([entry]) => document.documentElement.style.setProperty(
    "--header-h", `${Math.ceil(entry.target.getBoundingClientRect().height)}px`,
  )).observe($("header"));
  $("#tile-size").value = state.tile;
  $("#tile-size").addEventListener("input", (event) => {
    const scroller = $("#scroller");
    const first = Math.floor(scroller.scrollTop / (geometry.cell + GAP)) * geometry.columns;
    state.tile = Number(event.target.value);
    localStorage.setItem("tile", state.tile);
    layout();
    scroller.scrollTop = Math.floor(first / geometry.columns) * (geometry.cell + GAP);
    render();
  });
  $("#sort").addEventListener("change", (event) => {
    const sort = event.target.value;
    const order = DESC_SORTS.includes(sort) ? "desc" : "asc";
    applyFilters({ sort, order, seed: sort === "random" ? newSeed() : "" });
  });
  $("#order").addEventListener("click",
    () => applyFilters({ order: sortOrder() === "asc" ? "desc" : "asc" }));
  $("#reshuffle").addEventListener("click", () => applyFilters({ seed: newSeed() }));
}

const newSeed = () => 1 + Math.floor(Math.random() * 1e9);

function bindFilters() {
  $$(".dual").forEach(buildSlider);
  attachSuggestions($("#query"), {
    lastToken: true,
    browse: true,
    source: availableTags,
    onPick: (text) => {
      $("#query").value = "";
      addQueryTokens(text);
    },
  });
  $$("[data-filter]").forEach((box) => box.addEventListener("change",
    () => applyFilters({ [box.dataset.filter]: box.checked })));
  $("#kind").addEventListener("change", (event) => applyFilters({ kind: event.target.value }));
  $("#stars").addEventListener("change", (event) => applyFilters({ stars: event.target.value }));
  $("#suggest-close").addEventListener("click", () => applyFilters({ suggest: "" }));
  $("#unlabeled").addEventListener("click", toggleUnlabeled);
  $("#reset").addEventListener("click",
    () => applyFilters(Object.fromEntries(FILTER_KEYS.map((key) => [key, ""]))));
  $("#new-collection").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = event.target.querySelector("input");
    if (!input.value.trim()) return;
    await createCollection(input.value);
    input.value = "";
  });
}

function bindGrid() {
  const scroller = $("#scroller");
  let scheduled = false;
  scroller.addEventListener("scroll", () => {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => { scheduled = false; render(); });
  });
  new ResizeObserver(() => { layout(); render(); }).observe(scroller);
  scroller.addEventListener("mousedown", (event) => {
    if (!event.target.closest(".tile-ui")) startBand(event);
  });
  $("#grid").addEventListener("click", (event) => {
    const tile = event.target.closest(".tile");
    if (tile && !event.target.closest(".tile-ui") && !suppressClick) clickTile(event, tile);
  });
  // Меню звёзд закрывается кликом в любом другом месте, прокруткой и Esc.
  document.addEventListener("click", (event) => {
    if (starMenu && !event.target.closest(".star-menu, .stars-btn")) closeStarMenu();
  });
  scroller.addEventListener("scroll", closeStarMenu);
  $$("[data-batch]").forEach((b) => b.addEventListener("click", () => runBatch(b)));
  $("#batch-stars").addEventListener("change",
    (event) => event.target.value !== "" && runBatch(event.target, "stars"));
  attachSuggestions($("#batch-tag"), { onPick: (name) => { $("#batch-tag").value = name; } });
}

function bindOverlays() {
  $("#viewer .close").addEventListener("click", closeViewer);
  $("#viewer .prev").addEventListener("click", () => showAt(viewer.index - 1));
  $("#viewer .next").addEventListener("click", () => showAt(viewer.index + 1));
  $("#viewer-stage").addEventListener("wheel", wheelZoom, { passive: false });
  $("#viewer-stage").addEventListener("mousedown", startPan);
  $("#viewer-image").addEventListener("dblclick", resetZoom);
  $$(".close-mode").forEach((b) => b.addEventListener("click", () => setMode("gallery")));
  $$("[data-rate]").forEach((b) => b.addEventListener("click",
    () => calibrationRate(Number(b.dataset.rate))));
  $("#calibrate-back").addEventListener("click", () => calibrationStep(-1));
  $("#calibrate-skip").addEventListener("click", () => calibrationStep(1));
  $("#calibrate-run").addEventListener("click", runCalibration);
  $$("[data-practice]").forEach((b) => b.addEventListener("click",
    () => practiceAction(b.dataset.practice)));
  $("#practice-theme").addEventListener("change", (event) => {
    practice.theme = event.target.value;
    savePractice();
    loadPractice();
  });
  $("#practice-timer").addEventListener("change", (event) => {
    practice.seconds = Number(event.target.value);
    savePractice();
    startTimer(Boolean(practice.ids[practice.position]));
  });
  // Фокус на кнопке не должен перехватывать пробел и Enter после щелчка мышью.
  document.addEventListener("click", (event) => event.target.closest("button")?.blur());
  // То же для выпадающих списков: иначе после выбора не работают горячие клавиши.
  document.addEventListener("change", (event) => {
    if (event.target.matches("select")) event.target.blur();
  });
  document.addEventListener("keydown", onKey);
}

async function start() {
  bindHeader();
  bindFilters();
  bindGrid();
  bindOverlays();
  bindClouds();
  bindReference();
  discover.bind();
  syncControls();
  $("#update").addEventListener("click", startUpdate);
  pollUpdate();
  await Promise.all(
    [reloadList(), loadCollections(), loadClouds(), loadStats(), discover.loadSmart()]);
  if (currentMode() !== "gallery") setMode(currentMode());
}

start();
