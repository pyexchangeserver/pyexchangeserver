// Admin: script of the /admin pages only (loaded by no other page). Plain script, no framework.
// Keep the session notice current. The server ends the admin after 30 idle minutes (the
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

// Small screens can collapse the section list. The session controls stay in reach.
(function () {
  "use strict";
  const toggle = document.querySelector(".admin-nav-toggle");
  if (!toggle) return;
  toggle.setAttribute("aria-expanded", "false");
  toggle.addEventListener("click", function () {
    const open = toggle.getAttribute("aria-expanded") === "true";
    toggle.setAttribute("aria-expanded", String(!open));
  });
})();

// Rooms and receive-only mailboxes have no user password.
(function () {
  "use strict";
  const form = document.querySelector(".admin-new-account");
  if (!form) return;
  const kind = form.querySelector("select[name=kind]");
  const password = form.querySelector("input[name=password]");
  const generate = form.querySelector("input[name=generate]");
  function sync() {
    const person = kind.value === "User";
    password.closest(".field").hidden = !person;
    password.disabled = !person;
    generate.hidden = !person;
    generate.disabled = !person;
  }
  kind.addEventListener("change", sync);
  sync();
})();

// Limit matches to the names and descriptions of settings. Keep all fields in the
// form so that filtering and clearing the search preserve edits, even in closed groups.
(function () {
  "use strict";
  const search = document.querySelector(".admin-setting-search");
  if (!search) return;

  const input = search.querySelector("input");
  const status = search.querySelector("[role=status]");
  const groups = document.querySelectorAll(".admin-group");
  let previouslyOpen;
  function filter() {
    const term = input.value.trim().toLowerCase();
    if (term && !previouslyOpen) {
      previouslyOpen = new Set(Array.from(groups).filter(group => group.open));
    }
    let matches = 0;
    for (const group of groups) {
      const showAll = group.querySelector("summary").textContent.toLowerCase().includes(term);
      let visible = false;
      for (const field of group.querySelectorAll(".admin-setting")) {
        const label = field.querySelector("label");
        const name = label.htmlFor + " " + label.textContent;
        field.hidden = !showAll && !name.toLowerCase().includes(term);
        if (!field.hidden) {
          matches++;
          visible = true;
        }
      }
      group.hidden = !visible;
      if (term) group.open = visible;
      else if (previouslyOpen) group.open = previouslyOpen.has(group);
    }
    if (!term) previouslyOpen = null;
    status.textContent = !term ? "" : matches === 0 ? "No settings match. Try a shorter search."
      : matches === 1 ? "1 matching setting" : matches + " matching settings";
  }
  search.hidden = false;
  input.addEventListener("input", filter);
  filter();
})();
