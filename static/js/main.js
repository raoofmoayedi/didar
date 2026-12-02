(() => {
  "use strict";
  document.querySelectorAll(".product-photo").forEach(photo => {
    const fallback = () => {
      photo.hidden = true;
      photo.closest(".product-visual")?.classList.remove("has-photo");
    };
    photo.addEventListener("error", fallback);
    // Cached failures can finish before this deferred script starts.
    if (photo.complete && photo.naturalWidth === 0) fallback();
  });
  const key = "didar-compare-v1";
  const maxId = "9223372036854775807";
  const boxes = document.querySelectorAll(".compare-checkbox");
  const tray = document.getElementById("compare-tray");
  const count = document.getElementById("compare-count");
  const names = document.getElementById("compare-names");
  const compareLink = document.getElementById("compare-link");
  const comparePath = compareLink?.getAttribute("href") || "/compare/";
  let toastTimer;

  function normalizeSelection(items) {
    if (!Array.isArray(items)) return [];
    const result = [];
    const ids = new Set();
    for (const item of items) {
      if (!item || typeof item !== "object") continue;
      if (typeof item.id !== "string" && !(typeof item.id === "number" && Number.isSafeInteger(item.id))) continue;
      const id = String(item.id);
      if (!/^[1-9]\d{0,18}$/.test(id) || (id.length === 19 && id > maxId)) continue;
      if (ids.has(id) || typeof item.category !== "string" || !/^[a-z][a-z0-9_-]{0,49}$/.test(item.category)) continue;
      if (typeof item.title !== "string" || !item.title.trim()) continue;
      if (result.length && result[0].category !== item.category) continue;
      result.push({id, category: item.category, title: item.title.trim().slice(0, 255)});
      ids.add(id);
      if (result.length === 4) break;
    }
    return result;
  }

  function readSelection(fallback = []) {
    try { return normalizeSelection(JSON.parse(localStorage.getItem(key) || "[]")); }
    catch (_) { return fallback; }
  }

  let selected = readSelection();
  function toast(message) {
    const node = document.getElementById("toast");
    if (!node) return;
    node.textContent = message;
    node.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => { node.hidden = true; }, 4500);
  }
  function update(persist = true) {
    if (persist) {
      try { localStorage.setItem(key, JSON.stringify(selected)); }
      catch (_) { /* Selection also works when browser storage is unavailable. */ }
    }
    boxes.forEach(box => { box.checked = selected.some(item => item.id === box.dataset.id); });
    if (tray) tray.hidden = selected.length === 0;
    if (count) count.textContent = `(${selected.length.toLocaleString("fa-IR")} از ۴)`;
    if (names) names.textContent = selected.map(item => item.title).join(" · ");
    if (compareLink) {
      const url = new URL(comparePath, window.location.href);
      url.searchParams.set("ids", selected.map(item => item.id).join(","));
      compareLink.href = url.pathname + url.search;
      compareLink.setAttribute("aria-disabled", selected.length < 2 ? "true" : "false");
    }
  }
  boxes.forEach(box => box.addEventListener("change", () => {
    if (!box.checked) {
      selected = selected.filter(item => item.id !== box.dataset.id);
    } else if (selected.some(item => item.id === box.dataset.id)) {
      // A product can appear in more than one card on the same page.
    } else if (selected.length >= 4) {
      toast("حداکثر چهار محصول را می‌توانید مقایسه کنید.");
    } else if (selected.length && selected[0].category !== box.dataset.category) {
      toast("محصولات مقایسه باید از یک دسته باشند. ابتدا انتخاب‌های قبلی را پاک کنید.");
    } else {
      selected = normalizeSelection([...selected, {id: box.dataset.id, category: box.dataset.category, title: box.dataset.title}]);
    }
    update();
  }));
  document.getElementById("compare-clear")?.addEventListener("click", () => { selected = []; update(); });
  compareLink?.addEventListener("click", event => {
    if (selected.length < 2) { event.preventDefault(); toast("برای مقایسه دست‌کم دو محصول انتخاب کنید."); }
  });
  window.addEventListener("storage", event => {
    if (event.key !== key && event.key !== null) return;
    selected = readSelection();
    update(false);
  });
  window.addEventListener("pageshow", () => {
    selected = readSelection(selected);
    update(false);
  });
  document.getElementById("differences-only")?.addEventListener("change", event => {
    document.querySelectorAll(".spec-comparison.is-same").forEach(row => { row.hidden = event.target.checked; });
  });
  const compareQuestion = document.getElementById("compare-question");
  document.querySelectorAll("[data-compare-suggestion]").forEach(button => button.addEventListener("click", () => {
    if (!compareQuestion) return;
    const value = button.dataset.compareSuggestion;
    const current = compareQuestion.value.trim();
    if (!current.includes(value)) compareQuestion.value = (current ? current + "، " + value : value).slice(0, 200);
    compareQuestion.focus();
  }));
  const compareQuestionForm = document.querySelector(".compare-question-form");
  const compareSubmit = compareQuestionForm?.querySelector(".compare-submit");
  if (compareQuestionForm && compareSubmit) {
    const submitLabel = compareSubmit.innerHTML;
    compareQuestionForm.addEventListener("submit", () => {
      if (!compareQuestion?.value.trim()) return;
      compareSubmit.disabled = true;
      compareSubmit.textContent = "در حال بررسی…";
      compareQuestionForm.setAttribute("aria-busy", "true");
    });
    window.addEventListener("pageshow", () => {
      compareSubmit.disabled = false;
      compareSubmit.innerHTML = submitLabel;
      compareQuestionForm.removeAttribute("aria-busy");
    });
  }
  document.querySelectorAll("form[data-confirm]").forEach(form => form.addEventListener("submit", event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  }));
  // Without JavaScript the filter panel remains visible and usable.
  const filterButton = document.getElementById("filters-toggle");
  const filters = document.getElementById("search-filters");
  if (filterButton && filters && typeof window.matchMedia === "function") {
    const mobile = window.matchMedia("(max-width: 760px)");
    let expanded = Boolean(filters.querySelector(".errorlist"));
    function renderFilters() {
      filterButton.hidden = !mobile.matches;
      filterButton.setAttribute("aria-controls", "search-filters");
      filterButton.setAttribute("aria-expanded", String(!mobile.matches || expanded));
      filters.hidden = mobile.matches && !expanded;
    }
    filterButton.addEventListener("click", () => { expanded = !expanded; renderFilters(); });
    if (mobile.addEventListener) mobile.addEventListener("change", renderFilters);
    else mobile.addListener(renderFilters);
    renderFilters();
  }
  update();
})();
