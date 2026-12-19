// Reminders: script of the Reminders pages only (loaded by no other page).
// Plain script, no framework; every gesture is a thin layer over a
// plain POST. Four small jobs:
//   * refresh the list at once after the page's own write (the HX-Trigger `reminders-changed`;
//     live updates would do it a moment later anyway);
//   * clear the quick-add field once its reminder is added, and focus it from the "+" button;
//   * the Details form's switches show and hide the date rows (without script both rows are shown
//     and the server reads the date only when "Remind me on a Day" is ticked);
//   * Cancel closes the Details popover (Escape does too, through components.js).
(function () {
  "use strict";

  function refresh() {
    const pane = document.getElementById("reminders-live");
    if (pane && window.htmx) {
      window.htmx.trigger(pane, "sse:changed");
    }
  }

  document.body.addEventListener("reminders-changed", refresh);

  document.addEventListener("htmx:afterRequest", (event) => {
    const form = event.target;
    if (form && form.matches && form.matches("[data-quick-add]")) {
      // A validation response can be swappable too. Only a successful add returns 204.
      const added = event.detail.successful && (!event.detail.xhr || event.detail.xhr.status === 204);
      const input = form.querySelector("input[name=title]");
      const status = document.getElementById("quick-status");
      if (status) {
        status.textContent = added ? "Reminder added" : "Couldn’t add reminder";
      }
      if (added && input) {
        input.value = "";
        input.focus();
      }
    }
  });

  document.addEventListener("input", (event) => {
    if (event.target.closest("[data-quick-add]")) {
      document.getElementById("quick-status").textContent = "";
    }
  });

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    if (target.closest("[data-focus-quick-add]")) {
      const input = document.querySelector("[data-quick-add] input[name=title]");
      if (input) {
        input.focus();
      }
    }
    if (target.closest("[data-popover-close]")) {
      const slot = document.getElementById("reminder-popover");
      if (slot) {
        slot.replaceChildren();
      }
    }
  });

  document.addEventListener("change", (event) => {
    const box = event.target;
    if (!box.matches || !box.matches("[data-toggle]")) {
      return;
    }
    const targets = document.querySelectorAll('[data-toggle-target="' + box.dataset.toggle + '"]');
    for (const target of targets) {
      target.hidden = !box.checked;
      if (box.checked) {
        const field = target.querySelector?.("input") || target;
        field.focus?.();
      }
    }
  });
})();
