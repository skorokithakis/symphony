/* The settings page's two small behaviours: reveal a password, and add or
   remove a model alias row.  They live in this file because the server's
   Content-Security-Policy allows no inline script. */
(() => {
  const form = document.getElementById("settings-form");
  if (!form) return;

  form.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;

    const reveal = target.closest("[data-reveal]");
    if (reveal) {
      const input = document.getElementById(reveal.dataset.reveal);
      if (!input) return;
      const hidden = input.type === "password";
      input.type = hidden ? "text" : "password";
      reveal.setAttribute("aria-pressed", hidden ? "true" : "false");
      reveal.title = hidden ? "Hide" : "Show";
      reveal.setAttribute(
        "aria-label",
        reveal.getAttribute("aria-label").replace(/^(Show|Hide)/, hidden ? "Hide" : "Show"),
      );
      return;
    }

    const remove = target.closest("[data-model-remove]");
    if (remove) {
      remove.closest("[data-settings-model-row]")?.remove();
      return;
    }

    if (target.closest("#model-add")) {
      const template = document.getElementById("model-row-template");
      const rows = form.querySelector("[data-settings-model-rows]");
      if (!template || !rows) return;
      const row = template.content.firstElementChild.cloneNode(true);
      rows.appendChild(row);
      row.querySelector("input")?.focus();
    }
  });
})();
