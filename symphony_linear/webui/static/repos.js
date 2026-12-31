/* The Projects page's behaviour: a confirmation before Remove, and a filter
 * for the saved list.
 *
 * A plain, case-insensitive substring match on each project's name and URL.
 * Fuzzy or subsequence matching was considered and rejected: the projects on
 * one install usually share a remote prefix such as "git@github.com:acme/", so
 * almost any query would keep almost every row, and this page has no ranking
 * to put the real matches first.
 *
 * The field is rendered hidden and revealed here, so without script the page
 * stays exactly the plain list and the plain count it was before.  Rows are
 * hidden with the hidden attribute, which needs the page's stylesheet rule to
 * beat .repo-row's grid display. */
(function () {
  "use strict";

  /* Ask before archiving a project, like the secrets page does for a name.
   * This sits before the filter's guard so it never depends on the filter's
   * elements.  Without script the form submits and the archive just happens. */
  document.querySelectorAll("form[data-repo-remove]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm("Archive " + (form.dataset.repoName || "this project") + "?")) {
        event.preventDefault();
      }
    });
  });

  var field = document.getElementById("repo-filter");
  var count = document.getElementById("repo-count");
  var empty = document.getElementById("repo-empty");
  var rows = document.querySelectorAll("#repo-saved .repo-row");
  if (!field || !count || !empty || rows.length === 0) {
    return;
  }
  var total = rows.length;

  /* Read the name and URL from the row's own cells rather than from data
   * attributes, so the filter always matches what the row shows.  They are
   * matched separately: joining them would let a query match across the
   * boundary, which is not a name or a URL the user can see as one string. */
  function matches(row, query) {
    var name = row.querySelector(".repo-name");
    var url = row.querySelector(".repo-url");
    return (
      (name ? name.textContent : "").toLowerCase().indexOf(query) !== -1 ||
      (url ? url.textContent : "").toLowerCase().indexOf(query) !== -1
    );
  }

  function apply() {
    var query = field.value.trim().toLowerCase();
    var shown = 0;
    rows.forEach(function (row) {
      var match = query === "" || matches(row, query);
      row.hidden = !match;
      if (match) {
        shown += 1;
      }
    });
    count.textContent = query === "" ? String(total) : shown + " of " + total;
    empty.hidden = query === "" || shown > 0;
  }

  field.hidden = false;
  field.addEventListener("input", apply);
  /* A type=search field also fires "search" when the browser's own clear
   * button is used; not every browser fires "input" for that. */
  field.addEventListener("search", apply);
  /* Escape clears the field here rather than relying on the browser's own
   * handling, so the count and the rows return to the full list everywhere. */
  field.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && field.value !== "") {
      event.preventDefault();
      field.value = "";
      apply();
    }
  });
})();
