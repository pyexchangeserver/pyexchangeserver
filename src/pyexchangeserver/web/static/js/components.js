// Behaviour of the shared components (menus, dialogs). Plain script, no framework.

(function () {
  "use strict";

  // A popover is a <details>: close the open ones on an outside click or Escape.
  function closeMenus(except) {
    for (const menu of document.querySelectorAll("details.menu[open]")) {
      if (menu !== except) {
        menu.removeAttribute("open");
      }
    }
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    closeMenus(target.closest("details.menu"));
    // A dialog's Cancel: close it in place (the link still works without JavaScript).
    const dismiss = target.closest("[data-dismiss]");
    if (dismiss) {
      const dialog = dismiss.closest("[data-dismissable]");
      if (dialog) {
        event.preventDefault();
        dialog.remove();
      }
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") {
      return;
    }
    closeMenus(null);
    const dialog = document.querySelector("[data-dismissable]");
    if (dialog) {
      dialog.remove();
    }
  });
})();
