// All links, menus and forms also work on a full page load without scripts.
(function () {
  "use strict";

  const openDialogs = new WeakMap();
  const focusable = 'a[href], button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), summary, [tabindex="0"]';

  function visibleControls(container) {
    return Array.from(container.querySelectorAll(focusable)).filter(el => el.getClientRects().length);
  }

  // Without a selected option a single select shows its first enabled one; that is no change.
  function selectionChanged(select) {
    const options = Array.from(select.options);
    if (select.multiple) return options.some(option => option.selected !== option.defaultSelected);
    let initial = -1;
    options.forEach((option, index) => { if (option.defaultSelected) initial = index; });
    if (initial === -1 && !(select.size > 1)) initial = options.findIndex(option => !option.disabled);
    return select.selectedIndex !== initial;
  }

  // Escape leaves a settings sheet only when nothing typed or chosen there would be lost.
  function hasUnsavedChanges(container) {
    // An alert in a form means its save was refused: the values shown, though rendered as defaults,
    // are not stored. One outside a form (a list asking for the password) holds back no values.
    if (container.querySelector('form [role="alert"]')) return true;
    for (const field of container.querySelectorAll("input, textarea, select")) {
      // A half-typed date or time reads as an empty value.
      if (field.validity?.badInput) return true;
      if (field.type === "checkbox" || field.type === "radio") {
        if (field.checked !== field.defaultChecked) return true;
      } else if (field.tagName === "SELECT") {
        if (selectionChanged(field)) return true;
      } else if (field.type !== "hidden" && field.value !== field.defaultValue) {
        return true;
      }
    }
    return false;
  }

  function closeMenus(except) {
    for (const menu of document.querySelectorAll("details.menu[open]")) {
      if (menu !== except) menu.removeAttribute("open");
    }
  }

  function prepareDialog() {
    const dialog = document.querySelector("[data-dismissable]") || document.querySelector(".sheet");
    if (!dialog || openDialogs.has(dialog)) return;
    openDialogs.set(dialog, document.activeElement);
    const activeSection = dialog.querySelector('.sheet-section[aria-current="page"]');
    activeSection?.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (!dialog.contains(document.activeElement)) {
      const first = dialog.querySelector("[autofocus]") || activeSection || visibleControls(dialog)[0];
      first?.focus({ preventScroll: true });
    }
  }

  function dismiss(dialog, holder = dialog) {
    const previous = openDialogs.get(dialog);
    holder.remove();
    if (previous?.isConnected) previous.focus();
  }

  // A sheet that was hung over the page (Scheduled) goes by itself, and a mail that is being written
  // stays. One that came with its page has no other page under it: its links lead to one.
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("body > .sheet-backdrop a[href]");
    const holder = link?.closest(".sheet-backdrop");
    const close = holder?.querySelector(".sheet-close");
    const plain = !event.button && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    if (plain && close && link.getAttribute("href") === close.getAttribute("href")) {
      event.preventDefault();
      dismiss(holder.querySelector(".sheet"), holder);
    }
  });

  document.addEventListener("DOMContentLoaded", () => {
    prepareDialog();
    const toggle = document.querySelector(".password-toggle");
    if (toggle) {
      const input = document.getElementById(toggle.getAttribute("aria-controls"));
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        const reveal = input.type === "password";
        input.type = reveal ? "text" : "password";
        toggle.setAttribute("aria-pressed", String(reveal));
      });
    }
  });
  document.addEventListener("htmx:afterSettle", prepareDialog);

  // Back and Forward within an app: htmx fetches the page and puts it in the place of the whole
  // body. Only what is in <main> is to change. A mail that is being written hangs beside it and
  // stays; a question about the page that is left goes, and so does an open menu. (htmx looks for
  // the attribute in the page it was sent. Our pages do not have it: one that was opened before
  // this script knew of it would have what is in <main> in the place of everything.)
  document.addEventListener("htmx:historyCacheMissLoad", ({ detail }) => {
    const main = document.getElementById("main");
    const page = String(detail.response).replace('<main id="main"', "$& hx-history-elt");
    if (main && page !== detail.response) {
      detail.response = page;
      detail.historyElt = main;
      const cards = "body > .dialog-backdrop, body > .sheet-backdrop";
      for (const card of document.querySelectorAll(cards)) card.remove();
      closeMenus(null);
    }
  });

  // htmx takes over what it has put into the page a moment later, when the page has settled. The
  // second press of a double click on a folder came in that moment and followed the plain link: a
  // whole new page, and the mail that was being written was not on it. So it was with a form.
  const taken = new WeakSet();
  const LOADS = 'a[hx-get], form[hx-get], form[hx-post], [type="submit"][hx-post]';
  document.addEventListener("htmx:afterProcessNode", (event) => taken.add(event.target));
  for (const name of ["click", "submit"]) {
    document.addEventListener(name, (event) => {
      const used = event.target.closest?.(LOADS);
      if (used && !taken.has(used)) window.htmx?.process(used);
    }, true);
  }

  document.addEventListener("focusin", event => {
    if (event.target.closest) closeMenus(event.target.closest("details.menu"));
  });

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;
    closeMenus(target.closest("details.menu"));
    const cancel = target.closest("[data-dismiss]");
    if (cancel) {
      const dialog = cancel.closest("[data-dismissable]");
      if (dialog) {
        event.preventDefault();
        dismiss(dialog);
      }
    }
  });

  // A card is answered once: its form, sent again before the page that follows is there, would find
  // nothing left to delete, and "Not found" would be the page the person sees. (What htmx sends is
  // prevented already.) When no page has come after a while, it may be sent again.
  const answered = new WeakSet();
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches(".dialog-card")) return;
    if (answered.has(form)) {
      event.preventDefault();
    } else {
      answered.add(form);
      setTimeout(() => answered.delete(form), 10000);
    }
  });

  document.addEventListener("keydown", (event) => {
    // An input method uses Escape and the arrow keys to edit or cancel what it is composing. (Safari
    // says so by the code of the key alone.)
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    // Enter held down presses a button again and again, and then the button that gets the focus
    // next: the card "Delete Folder" opened and was answered by one press.
    if (event.repeat && event.key === "Enter" && event.target?.closest?.("a, button, summary")) {
      event.preventDefault();
      return;
    }
    const menu = event.target?.closest?.("details.menu");
    if (menu && ["ArrowDown", "ArrowUp"].includes(event.key) &&
        event.target.matches("summary, a, button")) {
      event.preventDefault();
      if (!menu.open) {
        closeMenus(menu);
        menu.open = true;
      }
      const items = visibleControls(menu).filter(el => !el.matches("summary"));
      const index = items.indexOf(event.target);
      const next = event.key === "ArrowDown" ? index + 1 : (index <= 0 ? items.length : index) - 1;
      items[next % items.length]?.focus();
      return;
    }
    if (event.key !== "Tab" && event.key !== "Escape") return;
    if (event.key === "Escape") {
      const open = menu?.open;
      closeMenus(null);
      if (open) {
        event.preventDefault();
        menu.querySelector("summary").focus();
        return;
      }
    }
    const dialog = document.querySelector("[data-dismissable]");
    const surface = dialog || document.querySelector(".sheet");
    if (!surface) return;
    if (event.key === "Escape") {
      if (dialog) {
        event.preventDefault?.();
        dismiss(dialog);
      } else if (!hasUnsavedChanges(surface)) {
        event.preventDefault?.();
        surface.querySelector(".sheet-close")?.click();
      }
      return;
    }
    const items = visibleControls(surface);
    const start = items[0];
    const end = items[items.length - 1];
    if (!items.includes(document.activeElement) || document.activeElement === (event.shiftKey ? start : end)) {
      event.preventDefault();
      (event.shiftKey ? end : start)?.focus();
    }
  });
})();
