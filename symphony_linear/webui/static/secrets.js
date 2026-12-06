/* The secrets page's one behaviour: ask before removing a name.  It lives in
   this file because the server's Content-Security-Policy allows no inline
   script.  Without script the form submits and the removal just happens. */
(() => {
  const list = document.querySelector("[data-secret-list]");
  if (!list) return;

  list.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (!window.confirm(`Remove ${form.dataset.secretName ?? ""}?`)) {
      event.preventDefault();
    }
  });
})();
