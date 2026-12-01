// Умные коллекции, предложения в коллекцию, страницы персонажей и «Мой вкус».
// Общие функции передаёт app.js: так модули не зависят друг от друга по кругу.
// Данные из базы вставляются только как текст (textContent), без innerHTML.

export function createDiscover({ $, el, api, toast, state, filterKeys, applyFilters, setMode }) {
  let saved = []; // умные коллекции
  let characters = [];

  // Остальные фильтры сбрасываются: так число картинок совпадает с тем, что было в списке.
  const cleared = () => Object.fromEntries(filterKeys.map((key) => [key, ""]));
  const openGallery = (changes) => {
    setMode("gallery");
    applyFilters({ ...cleared(), sort: "", order: "", seed: "", ...changes });
  };

  // ---------- умные коллекции ----------

  const savedKeys = [...filterKeys.filter((k) => !["unlabeled", "suggest", "recommend"].includes(k)),
    "sort", "order", "seed"];

  function currentParams() {
    const result = {};
    for (const key of savedKeys) {
      if (state.params.get(key)) result[key] = state.params.get(key);
    }
    return result;
  }

  const sameParams = (params) => savedKeys
    .every((key) => (state.params.get(key) || "") === (params[key] || ""));

  function renderSmart() {
    $("#smart").replaceChildren(...saved.map((item) => {
      const active = sameParams(item.params);
      return el("li", {},
        el("button", {
          className: active ? "pick active" : "pick",
          title: Object.entries(item.params).map(([k, v]) => `${k}: ${v}`).join("\n"),
          onclick: () => openGallery(active ? {} : item.params),
        }, `${item.name} (${item.count})`),
        el("button", { title: "Переименовать", onclick: () => renameSmart(item) }, "✎"),
        el("button", { title: "Удалить", onclick: () => deleteSmart(item) }, "×"));
    }));
  }

  async function loadSmart() {
    saved = (await api("/api/smart")).smart;
    renderSmart();
  }

  async function saveSmart() {
    const params = currentParams();
    if (!filterKeys.some((key) => params[key])) {
      toast(state.params.get("suggest") || state.params.get("unlabeled") || state.params.get("recommend")
        ? "Этот режим сохранить нельзя" : "Сначала задай фильтры");
      return;
    }
    const name = prompt("Имя умной коллекции");
    if (!name) return;
    await api("/api/smart", { method: "POST", body: { name, params } });
    await loadSmart();
  }

  async function renameSmart(item) {
    const name = prompt("Новое имя", item.name);
    if (!name) return;
    await api(`/api/smart/${item.id}`, { method: "PATCH", body: { name } });
    await loadSmart();
  }

  async function deleteSmart(item) {
    if (!confirm(`Удалить умную коллекцию «${item.name}»? Картинки останутся.`)) return;
    await api(`/api/smart/${item.id}`, { method: "DELETE" });
    await loadSmart();
  }

  // ---------- персонажи ----------

  const CHARACTER_SORTS = {
    count: (a, b) => b.count - a.count || a.display.localeCompare(b.display),
    liked: (a, b) => b.liked - a.liked || b.count - a.count,
    name: (a, b) => a.display.localeCompare(b.display),
  };

  function characterCard(item) {
    return el("button", {
      className: "character",
      onclick: () => openGallery({ q: item.name }),
    },
    el("img", { src: item.thumb, alt: "", loading: "lazy", decoding: "async" }),
    el("span", { className: "name" }, item.display),
    el("small", { className: "muted" },
      item.liked ? `${item.count} · любимых ${item.liked}` : String(item.count)));
  }

  function renderCharacters() {
    const needle = $("#characters-search").value.trim().toLowerCase();
    const found = characters
      .filter((item) => item.display.toLowerCase().includes(needle))
      .sort(CHARACTER_SORTS[$("#characters-sort").value]);
    $("#characters-count").textContent = `персонажей: ${found.length}`;
    $("#characters-list").replaceChildren(...found.map(characterCard));
    $("#characters-empty").hidden = found.length > 0;
  }

  async function openCharacters() {
    $("#characters-count").textContent = "Считаю…";
    characters = (await api("/api/characters")).characters;
    renderCharacters();
  }

  // ---------- мой вкус ----------

  const percent = (share) => `${share < 0.01 ? (share * 100).toFixed(1) : Math.round(share * 100)}%`;
  const times = (ratio) => `в ${ratio < 10 ? ratio.toFixed(1) : Math.round(ratio)}× чаще`;

  function profileTable(title, rows) {
    if (!rows.length) return null;
    return el("section", {}, el("h3", {}, title),
      el("table", {},
        el("tr", {}, ...["", "В любимых", "Во всей галерее", ""]
          .map((text) => el("th", {}, text))),
        ...rows.map((row) => el("tr", {},
          el("td", {}, el("button", {
            title: "Показать в галерее",
            onclick: () => openGallery({ q: row.name }),
          }, row.display)),
          el("td", {}, `${percent(row.share)} (${row.images} из ${row.samples})`),
          el("td", {}, percent(row.base_share)),
          el("td", {}, times(row.ratio))))));
  }

  // Режим «может понравиться»: по умолчанию по вкусу, другая сортировка — с вкусом при равенстве.
  // Повторное нажатие выходит из режима.
  const recommend = () => {
    const active = state.params.get("recommend") && !state.params.get("mode");
    openGallery(active ? {} : { recommend: "1", stars: "none" });
  };

  async function openTaste() {
    $("#taste-body").replaceChildren(el("p", { className: "muted" }, "Считаю…"));
    const data = await api("/api/taste");
    const enough = data.liked >= data.required;
    const intro = enough
      ? `Картинок с 4–5 звёздами: ${data.liked}. Ниже — что встречается у них заметно чаще, `
        + "чем во всей галерее."
      : `Мало оценок: картинок с 4–5 звёздами ${data.liked}, нужно не меньше ${data.required}. `
        + "Звёзды ставятся в просмотре (Shift+1…5) или пакетно по выделению.";
    const tables = [
      profileTable("Персонажи", data.characters), profileTable("Теги", data.tags),
    ].filter(Boolean);
    const nothing = enough && !tables.length
      ? el("p", { className: "muted" }, "Пока ни один тег не выделяется. Поставь больше оценок.")
      : null;
    $("#taste-body").replaceChildren(...[el("p", {}, intro), nothing, ...tables].filter(Boolean));
  }

  function bind() {
    $("#new-smart").addEventListener("click", saveSmart);
    $("#characters-search").addEventListener("input", renderCharacters);
    $("#characters-sort").addEventListener("change", renderCharacters);
    $("#recommend").addEventListener("click", recommend);
  }

  return { bind, loadSmart, renderSmart, openCharacters, openTaste };
}
