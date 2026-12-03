// Admin: script of the /admin pages only (loaded by no other page). Plain script, no framework.
// One job: keep the "open until" line honest. The server ends the admin after 30 idle minutes (the
// time is in `data-admin-until`); once that moment has passed the line says so and points back to
// the sign-in for the admin. The server is the authority: this only tells the person sooner.

(function () {
  "use strict";

  function refresh() {
    for (const element of document.querySelectorAll("[data-admin-until]")) {
      const until = Date.parse(element.getAttribute("data-admin-until") || "");
      if (Number.isNaN(until) || until > Date.now()) {
        continue;
      }
      element.textContent = "The admin has closed. Open it again to go on.";
      element.classList.add("admin-session-closed");
    }
  }

  window.setInterval(refresh, 30000);
  document.addEventListener("htmx:afterSwap", refresh);
  refresh();
})();

// A secret shown once (the backup encryption key): the button that goes on stays off until the box
// "I have saved it" is ticked, and leaving the page with the box unticked asks first. The server
// refuses the next step without the box too; this only tells the person sooner.
(function () {
  "use strict";

  const box = document.querySelector("[data-key-saved]");
  if (!box) {
    return;
  }
  const buttons = document.querySelectorAll("[data-needs-saved]");
  let leaving = false;

  function sync() {
    for (const button of buttons) {
      button.disabled = !box.checked;
    }
  }

  box.addEventListener("change", sync);
  for (const form of document.querySelectorAll("form")) {
    form.addEventListener("submit", function () {
      leaving = true;
    });
  }
  window.addEventListener("beforeunload", function (event) {
    if (!box.checked && !leaving) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  sync();
})();
