(() => {
  const rail = document.querySelector("[data-home-product-rail]");
  const controls = document.querySelector("[data-home-rail-controls]");
  if (!rail || !controls) return;
  const previous = controls.querySelector("[data-home-previous]");
  const next = controls.querySelector("[data-home-next]");
  if (!previous || !next) return;
  const rtl = getComputedStyle(rail).direction === "rtl";
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let frame = 0;

  function refresh() {
    frame = 0;
    const maximum = Math.max(0, rail.scrollWidth - rail.clientWidth);
    const offset = Math.abs(rail.scrollLeft);
    controls.hidden = maximum <= 3;
    previous.disabled = offset <= 3;
    next.disabled = offset >= maximum - 3;
  }

  function scheduleRefresh() {
    if (!frame) frame = window.requestAnimationFrame(refresh);
  }

  function move(direction) {
    const card = rail.querySelector(".product-card");
    if (!card) return;
    const gap = parseFloat(getComputedStyle(rail).columnGap) || 0;
    rail.scrollBy({
      left: (rtl ? -1 : 1) * direction * (card.getBoundingClientRect().width + gap),
      behavior: reducedMotion.matches ? "auto" : "smooth",
    });
  }

  previous.addEventListener("click", () => move(-1));
  next.addEventListener("click", () => move(1));
  rail.addEventListener("scroll", scheduleRefresh, {passive: true});
  window.addEventListener("resize", scheduleRefresh, {passive: true});
  refresh();
})();
