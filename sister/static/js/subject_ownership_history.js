(function () {
  "use strict";

  function showRetry(container, message) {
    var target = container.querySelector(
      "[data-subject-history-content], [data-subject-archive-content], [data-subject-valuations-content], " +
      "[data-subject-prior-ownership-content]"
    );
    if (!target) return;
    target.replaceChildren();
    var text = document.createElement("span");
    text.className = "text-muted me-2";
    text.textContent = message;
    var button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-sm btn-outline-primary";
    button.textContent = "Riprova";
    button.addEventListener("click", function () { load(container); });
    target.append(text, button);
    container.dataset.loaded = "error";
  }

  async function load(container) {
    if (container.dataset.loaded === "loading" || container.dataset.loaded === "done") return;
    container.dataset.loaded = "loading";
    var target = container.querySelector(
      "[data-subject-history-content], [data-subject-archive-content], [data-subject-valuations-content], " +
      "[data-subject-prior-ownership-content]"
    );
    if (target) target.setAttribute("aria-busy", "true");
    try {
      var response = await fetch(container.dataset.url, {
        credentials: "same-origin",
        headers: { Accept: "text/html" },
        cache: "no-store"
      });
      if (!response.ok) throw new Error("request failed");
      var html = await response.text();
      var parsed = new DOMParser().parseFromString(html, "text/html");
      var section = container.hasAttribute("data-subject-archive-lazy")
        ? parsed.querySelector("#documenti-archivio-completo")
        : container.hasAttribute("data-subject-valuations-lazy")
        ? parsed.querySelector("#subject-manual-valuations-fragment")
        : container.hasAttribute("data-subject-prior-ownership-lazy")
        ? parsed.querySelector("#subject-prior-ownership-fragment")
        : parsed.querySelector("[data-ownership-history]");
      if (!section) throw new Error("section missing");
      container.replaceWith(section);
    } catch (_error) {
      if (target) target.removeAttribute("aria-busy");
      showRetry(container, "La cronologia non è disponibile in questo momento.");
    }
  }

  function boot() {
    var containers = document.querySelectorAll(
      "[data-subject-history-lazy][data-url], [data-subject-archive-lazy][data-url], " +
      "[data-subject-valuations-lazy][data-url], [data-subject-prior-ownership-lazy][data-url]"
    );
    if (!containers.length) return;
    if (!("IntersectionObserver" in window)) {
      containers.forEach(load);
      return;
    }
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        observer.unobserve(entry.target);
        load(entry.target);
      });
    }, { rootMargin: "320px 0px" });
    containers.forEach(function (container) { observer.observe(container); });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot, { once: true });
  else boot();
})();
