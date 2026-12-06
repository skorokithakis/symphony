/* The document viewer's Wrap toggle (viewer.html), for a diff or a text
 * file with a body to show.  viewer.html includes this file only on those
 * pages, after the toolbar that holds the button, and without defer.
 *
 * The state lives in data-wrap on <main> and the stylesheet reads it: "on"
 * is the default, every line wrapped inside the panel; "off" keeps each line
 * on one row and makes the panel scroll sideways.
 *
 * One remembered choice serves every diff and text page on this device, and
 * it is kept in localStorage: nothing about it goes to the server.  A browser
 * that refuses storage (private mode, a blocked origin) throws, and that
 * only means the default: wrapped.
 *
 * Running synchronously before the document body below it is laid out is
 * what applies a remembered choice before the first paint, so the page never
 * jumps from the default. */
(function () {
  "use strict";

  var KEY = "symphony.viewer.wrap";

  var viewer = document.querySelector(".viewer");
  var button = document.getElementById("view-wrap");

  function apply(wrapped) {
    viewer.setAttribute("data-wrap", wrapped ? "on" : "off");
    button.setAttribute("aria-pressed", wrapped ? "true" : "false");
  }

  function remembered() {
    try {
      return localStorage.getItem(KEY) !== "off";
    } catch (error) {
      return true;
    }
  }

  var wrapped = remembered();
  apply(wrapped);
  button.hidden = false;

  button.addEventListener("click", function () {
    wrapped = !wrapped;
    apply(wrapped);
    try {
      localStorage.setItem(KEY, wrapped ? "on" : "off");
    } catch (error) {
      /* The choice still applies to this page without being remembered. */
    }
  });
})();
