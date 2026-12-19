// Contacts: script of the Contacts pages only (loaded by no other page).
// Plain script, no framework; every gesture is a thin layer over a
// plain POST. Four small jobs:
//   * keep the open contact's row highlighted (the list is swapped by htmx and by live updates);
//   * "Select All Contacts": show the checkboxes and the selection bar. Export vCard is a GET form
//     of its own (no CSRF token in the URL: it would land in the history and the proxy's log) that
//     gets the checked ids when it is submitted; Delete asks the server for a confirmation naming
//     how many contacts go (the dialog posts them to /contacts/delete);
//   * make the list refresh at once after the page's own save (the HX-Trigger `contacts-changed`);
//   * the photo: shrink the chosen file in a canvas until its base64 fits the 48 KB the phone
//     accepts, and put it in the form's hidden fields (the server checks it all again).
(function () {
  "use strict";

  const PHOTO_BASE64_LIMIT = 48 * 1024;
  const PHOTO_SIDES = [320, 256, 192, 128, 96, 64];
  const PHOTO_QUALITIES = [0.85, 0.7, 0.55, 0.4, 0.3];

  // ---- the open row ---------------------------------------------------------------------

  function openContactId() {
    const match = /^\/contacts\/c\/(\d+)/.exec(window.location.pathname);
    return match ? match[1] : null;
  }

  function markOpenRow() {
    const open = openContactId();
    for (const row of document.querySelectorAll(".contact-row[data-mid]")) {
      if (open !== null && row.dataset.mid === open) {
        row.setAttribute("aria-current", "true");
      } else {
        row.removeAttribute("aria-current");
      }
    }
  }

  document.addEventListener("click", (event) => {
    const row = event.target.closest && event.target.closest(".contact-row[data-mid]");
    if (row) {
      for (const other of document.querySelectorAll(".contact-row[aria-current]")) {
        other.removeAttribute("aria-current");
      }
      row.setAttribute("aria-current", "true");
    }
  });
  document.addEventListener("htmx:afterSettle", markOpenRow);
  window.addEventListener("popstate", markOpenRow);
  document.addEventListener("DOMContentLoaded", markOpenRow);

  // ---- select all / the selection bar -----------------------------------------------------

  function selectionForm() {
    return document.getElementById("contacts-selection");
  }

  function updateSelection() {
    const form = selectionForm();
    if (!form) {
      return;
    }
    const bar = form.querySelector("[data-selection-bar]");
    const checked = form.querySelectorAll(".contact-check:checked").length;
    if (bar) {
      bar.hidden = !form.classList.contains("selecting");
      const count = bar.querySelector("[data-selection-count]");
      if (count) {
        count.textContent = checked === 1 ? "1 selected" : checked + " selected";
      }
      // Export and Delete act on the selection: with nothing selected they do nothing
      for (const button of bar.querySelectorAll("[data-selection-needs]")) {
        button.disabled = checked === 0;
      }
    }
  }

  function endSelection() {
    const form = selectionForm();
    if (form) {
      form.classList.remove("selecting");
      for (const box of form.querySelectorAll(".contact-check")) {
        box.checked = false;
      }
      updateSelection();
    }
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const selectAll = target.closest("[data-select-all]");
    if (selectAll || target.closest("[data-select-some]")) {
      const form = selectionForm();
      if (form) {
        form.classList.add("selecting");
        for (const box of form.querySelectorAll(".contact-check")) {
          box.checked = Boolean(selectAll);
        }
        updateSelection();
      }
    } else if (target.closest("[data-selection-clear]")) {
      endSelection();
    } else if (target.closest(".selecting .contact-row[data-mid]")) {
      // Keep the whole row tappable while picking contacts on small screens.
      event.preventDefault();
      event.stopPropagation();
      target.closest(".contact-item").querySelector(".contact-check").click();
    }
  }, true);
  document.addEventListener("change", (event) => {
    if (event.target.matches && event.target.matches(".contact-check")) {
      updateSelection();
    }
  });

  // The checked contacts go into the export form's query string as `mid` fields.
  function addSelectedIds(event) {
    const exportForm = event.target;
    if (!exportForm || exportForm.id !== "contacts-export") {
      return;
    }
    for (const box of document.querySelectorAll("#contacts-selection .contact-check:checked")) {
      event.formData.append("mid", box.value);
    }
  }
  document.addEventListener("formdata", addSelectedIds);

  // ---- refresh the list after the page's own save -------------------------------------------

  document.body.addEventListener("contacts-changed", () => {
    const pane = document.getElementById("contacts-live");
    if (pane && window.htmx) {
      window.htmx.trigger(pane, "sse:changed");
    }
  });

  // ---- the photo ------------------------------------------------------------------------------

  function loadImage(file) {
    if (window.createImageBitmap) {
      return window.createImageBitmap(file);
    }
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const image = new Image();
      image.onload = () => {
        URL.revokeObjectURL(url);
        resolve(image);
      };
      image.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("not an image"));
      };
      image.src = url;
    });
  }

  // The centre square of the image as a JPEG of at most PHOTO_BASE64_LIMIT base64 characters, or
  // null when even the smallest size is too large.
  function shrink(image) {
    const width = image.width;
    const height = image.height;
    const side = Math.min(width, height);
    const sx = (width - side) / 2;
    const sy = (height - side) / 2;
    for (const size of PHOTO_SIDES) {
      const canvas = document.createElement("canvas");
      canvas.width = size;
      canvas.height = size;
      const context = canvas.getContext("2d");
      context.fillStyle = "#fff";
      context.fillRect(0, 0, size, size);
      context.drawImage(image, sx, sy, side, side, 0, 0, size, size);
      for (const quality of PHOTO_QUALITIES) {
        const url = canvas.toDataURL("image/jpeg", quality);
        const base64 = url.slice(url.indexOf(",") + 1);
        if (base64.length <= PHOTO_BASE64_LIMIT) {
          return base64;
        }
      }
    }
    return null;
  }

  function initials(form) {
    const initial = (name) => Array.from((form.elements.namedItem(name)?.value || "").trim())[0] || "";
    return ((initial("first") + initial("last")) || initial("company") || "?").toUpperCase();
  }

  document.addEventListener("input", (event) => {
    const field = event.target;
    if (field.form?.id === "contact-form" && ["first", "last", "company"].includes(field.name)) {
      const preview = field.form.querySelector(".monogram[data-photo-preview]");
      if (preview) {
        preview.textContent = initials(field.form);
      }
    }
  });

  function setPhoto(form, base64) {
    const action = form.querySelector("[data-photo-action]");
    const data = form.querySelector("[data-photo-data]");
    const preview = form.querySelector("[data-photo-preview]");
    if (!action || !data) {
      return;
    }
    const remove = form.querySelector("[data-photo-remove]");
    if (remove) {
      remove.hidden = base64 === null;
    }
    if (base64 === null) {
      action.value = "remove";
      data.value = "";
      if (preview && preview.tagName === "IMG") {
        const placeholder = document.createElement("span");
        placeholder.className = "contact-photo contact-photo-large monogram";
        placeholder.setAttribute("data-photo-preview", "");
        placeholder.textContent = initials(form);
        preview.replaceWith(placeholder);
      }
      return;
    }
    action.value = "replace";
    data.value = base64;
    if (preview && preview.tagName === "IMG") {
      preview.src = "data:image/jpeg;base64," + base64;
    } else if (preview) {
      const image = document.createElement("img");
      image.className = "contact-photo contact-photo-large";
      image.alt = "";
      image.setAttribute("data-photo-preview", "");
      image.src = "data:image/jpeg;base64," + base64;
      preview.replaceWith(image);
    }
  }

  document.addEventListener("change", async (event) => {
    const input = event.target;
    if (!input.matches || !input.matches("[data-photo-input]") || !input.files.length) {
      return;
    }
    const form = input.closest("form");
    try {
      const base64 = shrink(await loadImage(input.files[0]));
      if (base64 === null) {
        window.alert("That photo could not be made small enough.");
      } else {
        setPhoto(form, base64);
      }
    } catch (error) {
      window.alert("That file is not a photo this browser can read.");
    }
    input.value = "";
  });

  document.addEventListener("click", (event) => {
    const remove = event.target.closest && event.target.closest("[data-photo-remove]");
    if (remove) {
      setPhoto(remove.closest("form"), null);
    }
  });
})();
