// Compose: drives the panel docked at the bottom right of the Mail pages. Plain script;
// the editor is Squire. Every gesture is a thin layer over a plain POST the server answers without
// a browser (/mail/compose/save, send, attach, attach/remove, discard).
//
// Drafts: the server draft is made when the user pauses for 5 s with something typed; later saves
// come at most every 30 s while typing, and when the panel loses focus, is closed or the page is
// left (a keepalive fetch); a save is sent only when the content changed. Every save carries the
// draft's change number (409: it changed elsewhere) and the page's compose_id (Send repeated after
// a lost answer does not mail twice; a save arriving after the send does not re-create the draft).
// A draft deleted elsewhere (410) is never made again by itself: the panel says so and offers
// "Save as New Draft", which drops the files it listed (they went with the draft).
(function () {
  "use strict";

  const SAVE_PAUSE_MS = 5000;
  const SAVE_EVERY_MS = 30000;
  const KEEPALIVE_LIMIT = 60000;
  const ADDRESS = /^[^@\s<>,;"()[\]\\]+@[^@\s<>,;"()[\]\\]+\.[^@\s<>,;"()[\]\\]{2,}$/;
  const FIELDS = ["to", "cc", "bcc"];

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  // ---- addresses -----------------------------------------------------------------------------

  // "Ada Lovelace <ada@x.org>", "<ada@x.org>" or "ada@x.org" -> {name, address}; text that is none
  // of these -> {name: "", address: text} (a chip shown as invalid).
  function parseAddress(text) {
    const trimmed = text.trim();
    const angle = /^(?:"?([^"<]*?)"?\s*)?<([^<>]+)>$/.exec(trimmed);
    if (angle) {
      return { name: (angle[1] || "").trim(), address: angle[2].trim() };
    }
    return { name: "", address: trimmed };
  }

  function formatAddress(person) {
    const name = person.name.replace(/["<>,;\r\n]/g, " ").replace(/\s+/g, " ").trim();
    return name ? name + " <" + person.address + ">" : person.address;
  }

  // Split a pasted or typed run ("a@x.org, Bob <b@y.org>; c@z.org") into entries at the commas and
  // semicolons that are outside angle brackets and quotes.
  function splitEntries(text) {
    const entries = [];
    let current = "";
    let quoted = false;
    let angle = false;
    for (const ch of text) {
      if (ch === '"') {
        quoted = !quoted;
      } else if (!quoted && ch === "<") {
        angle = true;
      } else if (!quoted && ch === ">") {
        angle = false;
      }
      if (!quoted && !angle && (ch === "," || ch === ";" || ch === "\n")) {
        entries.push(current);
        current = "";
      } else {
        current += ch;
      }
    }
    entries.push(current);
    return entries.map((entry) => entry.trim()).filter((entry) => entry !== "");
  }

  // ---- what the editor takes in ------------------------------------------------------------

  // HTML put into the editor (a paste, a drop, the reopened draft) is cleaned here before Squire
  // takes it. Squire's own default keeps data-* attributes, ids, names and form controls, and the
  // panel's script finds its own parts by data-* attributes and ids: pasted markup must not be
  // able to look like a recipient chip or a file row. (The server cleans the body again on every
  // save; this keeps the editor itself honest.)
  function sanitizeToDOMFragment(html) {
    const cleaned = window.DOMPurify.sanitize(html, {
      ALLOW_UNKNOWN_PROTOCOLS: true,
      ALLOW_DATA_ATTR: false,
      FORBID_ATTR: ["id", "name"],
      FORBID_TAGS: ["form", "input", "button", "select", "textarea"],
      WHOLE_DOCUMENT: false,
      RETURN_DOM: true,
      RETURN_DOM_FRAGMENT: true,
      FORCE_BODY: false,
    });
    return cleaned ? document.importNode(cleaned, true) : document.createDocumentFragment();
  }

  // ---- the panel ---------------------------------------------------------------------------------

  class Compose {
    constructor(panel) {
      this.panel = panel;
      this.defaultTitle = panel.getAttribute("aria-label");
      this.form = panel.querySelector(".compose-form");
      this.composeId = panel.getAttribute("data-compose-id");
      const mid = panel.getAttribute("data-mid");
      this.mid = mid ? parseInt(mid, 10) : null;
      this.createdHere = this.mid === null;
      const cn = panel.getAttribute("data-cn");
      this.cn = cn ? parseInt(cn, 10) : null;
      this.source = panel.getAttribute("data-source") || "";
      const forward = panel.getAttribute("data-forward-from");
      this.forwardFrom = forward ? parseInt(forward, 10) : null;
      this.cap = parseInt(panel.getAttribute("data-size-cap") || "0", 10);
      this.timer = null;
      this.lastSaveAt = 0;
      this.inflight = null;
      this.sending = false;
      this.closed = false;
      // The draft was deleted (or sent) elsewhere: nothing is saved until "Save as New Draft".
      this.gone = false;
      this.lostFiles = 0;
      this.uploads = Promise.resolve();
      const options = { addLinks: true };
      if (window.DOMPurify) {
        options.sanitizeToDOMFragment = sanitizeToDOMFragment;
      }
      this.editor = new window.Squire(panel.querySelector("#compose-editor"), options);
      this.root = this.editor.getRoot();
      this.editor.setHTML(panel.querySelector("#compose-initial").value);
      this.initialHash = this.hash();
      this.savedHash = this.mid === null ? null : this.initialHash;
      this.wire();
      this.refreshTitle();
      this.focusStart();
    }

    // The panel's own part for a selector: never a look-alike inside the message being written.
    $(selector) {
      const found = this.panel.querySelector(selector);
      if (!found || !this.root.contains(found)) {
        return found;
      }
      return this.outside(this.panel.querySelectorAll(selector))[0] || null;
    }

    outside(nodes) {
      return Array.from(nodes).filter((node) => !this.root.contains(node));
    }

    // -- state --------------------------------------------------------------------------------

    people(field) {
      return this.outside(this.panel.querySelectorAll('[data-chips="' + field + '"] .chip')).map(
        (chip) => ({
          name: chip.getAttribute("data-name") || "",
          address: chip.getAttribute("data-address") || "",
        }),
      );
    }

    values() {
      const sender = this.$("#compose-from");
      return {
        from: sender ? sender.value : "",
        to: this.people("to").map(formatAddress),
        cc: this.people("cc").map(formatAddress),
        bcc: this.people("bcc").map(formatAddress),
        subject: this.$("#compose-subject").value,
        body: this.editor.getHTML(),
        keep: this.forwardKeep(),
      };
    }

    hash() {
      return JSON.stringify(this.values());
    }

    unsaved() {
      const reference = this.savedHash === null ? this.initialHash : this.savedHash;
      return this.hash() !== reference;
    }

    forwardKeep() {
      return this.outside(this.panel.querySelectorAll("[data-forward-number]")).map((item) =>
        item.getAttribute("data-forward-number"),
      );
    }

    body(extra) {
      const values = this.values();
      const params = new URLSearchParams();
      params.set("compose_id", this.composeId);
      if (this.mid !== null) {
        params.set("mid", String(this.mid));
      }
      if (this.cn !== null) {
        params.set("cn", String(this.cn));
      }
      params.set("from", values.from);
      for (const field of FIELDS) {
        for (const entry of values[field]) {
          params.append(field, entry);
        }
      }
      params.set("subject", values.subject);
      params.set("body", values.body);
      params.set("in_reply_to", this.form.elements.in_reply_to.value);
      params.set("references", this.form.elements.references.value);
      params.set("source", this.source);
      if (this.forwardFrom !== null && this.mid === null) {
        params.set("forward", String(this.forwardFrom));
        params.set("forward_keep", values.keep.join(","));
      }
      for (const [key, value] of Object.entries(extra || {})) {
        params.set(key, value);
      }
      return params;
    }

    status(text) {
      this.$(".compose-status").textContent = text;
    }

    refreshTitle() {
      const subject = this.$("#compose-subject").value.trim();
      const title = this.$("#compose-title");
      title.textContent = subject || this.defaultTitle;
    }

    focusStart() {
      if (this.people("to").length === 0) {
        this.$('[data-chip-input="to"]').focus();
      } else {
        this.editor.moveCursorToStart();
        this.editor.focus();
      }
    }

    // -- saving -------------------------------------------------------------------------------

    // Recipient blur is delayed so a click on a suggestion can win. An explicit action must
    // also include an address the user just finished typing before that delay ran out.
    commitRecipients() {
      for (const input of this.outside(this.panel.querySelectorAll("[data-chip-input]"))) {
        if (input.value.trim()) {
          this.commit(input);
        }
      }
    }

    saveNow() {
      if (this.sending || this.closed || this.gone || !this.$(".compose-dialog").hidden ||
          !this.$(".compose-later").hidden) {
        return;
      }
      this.commitRecipients();
      if (this.mid !== null && !this.unsaved()) {
        this.status("Draft saved");
        return;
      }
      this.save({ create: true });
    }

    changed() {
      this.refreshTitle();
      this.schedule();
    }

    schedule() {
      if (this.closed || this.sending || this.gone) {
        return;
      }
      if (this.mid === null) {
        window.clearTimeout(this.timer);
        this.timer = window.setTimeout(() => {
          this.timer = null;
          this.save();
        }, SAVE_PAUSE_MS);
      } else if (this.timer === null) {
        const wait = Math.max(2000, SAVE_EVERY_MS - (Date.now() - this.lastSaveAt));
        this.timer = window.setTimeout(() => {
          this.timer = null;
          this.save();
        }, wait);
      }
    }

    // Save now unless nothing changed. ``create`` makes the draft even when nothing was typed (an
    // attachment needs one); ``force`` overwrites a draft that changed elsewhere; ``keepalive``
    // is for a page that is going away.
    save(options) {
      const opts = options || {};
      if (this.gone) {
        return Promise.resolve(false); // only "Save as New Draft" makes it again
      }
      if (this.inflight) {
        return this.inflight.then(() => this.save(opts));
      }
      window.clearTimeout(this.timer);
      this.timer = null;
      const hash = this.hash();
      if (!opts.force && hash === this.savedHash) {
        return Promise.resolve(true);
      }
      if (!opts.create && !opts.force && this.mid === null && hash === this.initialHash) {
        return Promise.resolve(true);
      }
      const body = this.body(opts.force ? { force: "1" } : {}).toString();
      this.status("Saving…");
      this.inflight = fetch("/mail/compose/save", {
        method: "POST",
        credentials: "same-origin",
        keepalive: !!opts.keepalive && body.length < KEEPALIVE_LIMIT,
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRF-Token": csrfToken(),
        },
        body: body,
      })
        .then((response) => response.json().then((json) => ({ status: response.status, json })))
        .then(({ status, json }) => this.saved(status, json, hash))
        .catch(() => {
          this.status("Could not save. Will try again.");
          this.schedule();
          return false;
        })
        .finally(() => {
          this.inflight = null;
          this.lastSaveAt = Date.now();
        });
      return this.inflight;
    }

    saved(status, json, hash) {
      if (status === 200 && json.sent) {
        this.finish("Message sent");
        return false;
      }
      if (status === 200 && json.ok) {
        this.mid = json.mid;
        this.cn = json.cn;
        this.savedHash = hash;
        this.forwardFrom = null;
        this.renderFiles(json.attachments || []);
        this.panel.setAttribute("data-mid", String(json.mid));
        this.status(json.note ? "Draft saved. " + json.note : "Draft saved");
        if (this.unsaved()) {
          this.schedule();
        }
        return true;
      }
      return this.failed(status, json);
    }

    failed(status, json) {
      if (status === 409 && json.conflict) {
        this.cn = json.cn;
        this.$(".compose-conflict").hidden = false;
        this.status("");
        return false;
      }
      if (status === 410) {
        this.markGone();
        return false;
      }
      this.status(json && json.error ? json.error : "That did not work.");
      return false;
    }

    // The server has no such draft any more (deleted on the phone or the Mac, or sent from another
    // tab). What it holds is the truth: no draft, so no files either. Saving or sending from here
    // would make a new message out of the fields alone, WITHOUT the files the panel listed, and
    // could mail it twice; so nothing goes until the user chooses "Save as New Draft".
    markGone() {
      this.gone = true;
      window.clearTimeout(this.timer);
      this.timer = null;
      const list = this.$(".compose-files");
      this.lostFiles = Array.from(list.children).filter(
        (item) => !item.classList.contains("is-uploading"),
      ).length;
      this.renderFiles([]);
      this.$(".compose-gone").hidden = false;
      this.status(this.lostFiles ? "The attachments it had are gone with it." : "");
    }

    saveAsNew() {
      this.gone = false;
      this.$(".compose-gone").hidden = true;
      const lost = this.lostFiles;
      this.lostFiles = 0;
      this.mid = null;
      this.cn = null;
      this.savedHash = null;
      this.createdHere = true;
      this.panel.removeAttribute("data-mid");
      return this.save({ create: true }).then((ok) => {
        if (ok && !this.closed) {
          this.status(
            lost
              ? "Saved as a new draft. Its attachments were not kept: attach them again."
              : "Draft saved",
          );
        }
        return ok;
      });
    }

    // -- attachments --------------------------------------------------------------------------

    renderFiles(files) {
      const list = this.$(".compose-files");
      for (const item of Array.from(list.children)) {
        if (!item.classList.contains("is-uploading")) {
          item.remove();
        }
      }
      for (const file of files) {
        const item = document.createElement("li");
        item.className = "compose-file";
        item.setAttribute("data-number", String(file.number));
        const name = document.createElement("a");
        name.className = "compose-file-name";
        name.href = "/mail/message/" + this.mid + "/attachment/" + file.number;
        name.target = "_blank";
        name.rel = "noopener";
        name.textContent = file.name || "attachment";
        const size = document.createElement("span");
        size.className = "secondary";
        size.textContent = sizeText(file.size);
        item.append(name, size, this.removeButton(file.name));
        list.insertBefore(item, list.querySelector(".is-uploading"));
      }
      list.hidden = list.children.length === 0;
    }

    removeButton(name) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chip-remove";
      button.setAttribute("data-remove-file", "");
      button.setAttribute("aria-label", "Remove " + (name || "attachment"));
      button.textContent = "×";
      return button;
    }

    attach(files) {
      for (const file of Array.from(files)) {
        this.uploads = this.uploads.then(() => this.upload(file));
      }
    }

    upload(file) {
      const list = this.$(".compose-files");
      const item = document.createElement("li");
      item.className = "compose-file is-uploading";
      const label = document.createElement("span");
      label.className = "compose-file-name";
      label.textContent = file.name;
      const progress = document.createElement("progress");
      progress.max = 100;
      progress.value = 0;
      item.append(label, progress);
      list.append(item);
      list.hidden = false;
      const fail = (text) => {
        item.classList.add("is-failed");
        item.classList.remove("is-uploading");
        progress.remove();
        label.textContent = file.name + " — " + text;
        item.append(this.removeButton(file.name));
        item.setAttribute("data-failed", "");
      };
      if (this.cap && file.size > this.cap) {
        fail("too big");
        return Promise.resolve();
      }
      return this.save({ create: true }).then((ok) => {
        if (!ok || this.mid === null) {
          fail("not saved");
          return null;
        }
        return new Promise((resolve) => {
          const data = new FormData();
          data.append("compose_id", this.composeId);
          data.append("mid", String(this.mid));
          if (this.cn !== null) {
            data.append("cn", String(this.cn));
          }
          // The header of the file's own part does not carry a name faithfully (a quote in it goes
          // as %22), so the part has a fixed one.
          data.append("file_name", file.name);
          data.append("file_type", file.type);
          data.append("file", file, "file");
          const request = new XMLHttpRequest();
          request.open("POST", "/mail/compose/attach");
          request.setRequestHeader("X-CSRF-Token", csrfToken());
          request.upload.onprogress = (event) => {
            if (event.lengthComputable) {
              progress.value = Math.round((event.loaded / event.total) * 100);
            }
          };
          request.onerror = () => {
            fail("could not upload");
            resolve();
          };
          request.onload = () => {
            let json = {};
            try {
              json = JSON.parse(request.responseText);
            } catch (error) {
              json = {};
            }
            item.remove();
            if (request.status === 200 && json.ok) {
              this.cn = json.cn;
              this.savedHash = this.hash();
              this.renderFiles(json.attachments || []);
            } else if (request.status === 409 && json.conflict) {
              this.failed(409, json);
              fail("changed elsewhere");
            } else {
              list.append(item);
              fail(json.error || "could not upload");
            }
            resolve();
          };
          request.send(data);
        });
      });
    }

    removeFile(item) {
      if (item.hasAttribute("data-forward-number")) {
        item.remove(); // a forwarded file not yet in the draft: simply not taken along
        this.$(".compose-files").hidden = this.$(".compose-files").children.length === 0;
        this.changed();
        return;
      }
      if (item.hasAttribute("data-failed") || !item.hasAttribute("data-number")) {
        item.remove();
        return;
      }
      const params = new URLSearchParams({
        mid: String(this.mid),
        number: item.getAttribute("data-number"),
      });
      if (this.cn !== null) {
        params.set("cn", String(this.cn));
      }
      this.uploads = this.uploads.then(() =>
        fetch("/mail/compose/attach/remove", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-CSRF-Token": csrfToken(),
          },
          body: params.toString(),
        })
          .then((response) => response.json().then((json) => ({ status: response.status, json })))
          .then(({ status, json }) => {
            if (status === 200 && json.ok) {
              this.cn = json.cn;
              this.savedHash = this.hash();
              this.renderFiles(json.attachments || []);
            } else {
              this.failed(status, json);
            }
          })
          .catch(() => this.status("Could not remove the file.")),
      );
    }

    // -- send, close ----------------------------------------------------------------------------

    send() {
      if (this.sending) {
        return Promise.resolve();
      }
      if (this.gone) {
        this.status("This draft was deleted elsewhere. Choose Save as New Draft first.");
        return Promise.resolve();
      }
      this.commitRecipients();
      const recipients = FIELDS.reduce((n, field) => n + this.people(field).length, 0);
      if (recipients === 0) {
        this.status("Add at least one recipient.");
        this.$('[data-chip-input="to"]').focus();
        return Promise.resolve();
      }
      if (this.$(".chip.is-invalid")) {
        this.status("Fix or remove the addresses marked in red.");
        return Promise.resolve();
      }
      this.sending = true;
      window.clearTimeout(this.timer);
      this.$('[data-compose="send"]').disabled = true;
      this.status("Sending…");
      const wait = this.inflight || this.uploads;
      return Promise.resolve(wait)
        .then(() => this.uploads)
        .then(() =>
          fetch("/mail/compose/send", {
            method: "POST",
            credentials: "same-origin",
            headers: {
              "Content-Type": "application/x-www-form-urlencoded",
              "X-CSRF-Token": csrfToken(),
            },
            body: this.body({}).toString(),
          }),
        )
        .then((response) => response.json().then((json) => ({ status: response.status, json })))
        .then(({ status, json }) => {
          if (status === 200 && json.sent) {
            this.finish("Message sent");
            return;
          }
          this.sending = false;
          this.$('[data-compose="send"]').disabled = false;
          this.failed(status, json);
        })
        .catch(() => {
          this.sending = false;
          this.$('[data-compose="send"]').disabled = false;
          this.status("Could not send. Check your connection and try again.");
        });
    }

    // Send later: the dialog asks for a date and time (in the user's zone, which the server reads
    // the text in), and the server saves the draft, checks it can be sent, and holds it.
    later(action) {
      const dialog = this.$(".compose-later");
      const when = dialog.querySelector('[data-later="when"]');
      const error = dialog.querySelector('[data-later="error"]');
      const fail = (text) => {
        error.textContent = text;
        error.hidden = false;
      };
      if (action === "open") {
        this.commitRecipients();
        if (this.sending) {
          return Promise.resolve();
        }
        error.hidden = true;
        dialog.hidden = false;
        when.focus();
        return Promise.resolve();
      }
      if (action === "cancel") {
        dialog.hidden = true;
        return Promise.resolve();
      }
      if (this.sending || this.gone) {
        return Promise.resolve();
      }
      if (!when.value) {
        fail("Choose a date and a time.");
        return Promise.resolve();
      }
      const recipients = FIELDS.reduce((n, field) => n + this.people(field).length, 0);
      if (recipients === 0) {
        fail("Add at least one recipient.");
        return Promise.resolve();
      }
      if (this.$(".chip.is-invalid")) {
        fail("Fix or remove the addresses marked in red.");
        return Promise.resolve();
      }
      this.sending = true;
      window.clearTimeout(this.timer);
      error.hidden = true;
      this.status("Scheduling…");
      return Promise.resolve(this.inflight || this.uploads)
        .then(() => this.uploads)
        .then(() =>
          fetch("/mail/compose/schedule", {
            method: "POST",
            credentials: "same-origin",
            headers: {
              "Content-Type": "application/x-www-form-urlencoded",
              "X-CSRF-Token": csrfToken(),
            },
            body: this.body({ when: when.value }).toString(),
          }),
        )
        .then((response) => response.json().then((json) => ({ status: response.status, json })))
        .then(({ status, json }) => {
          if (status === 200 && json.scheduled) {
            this.finish("Scheduled for " + json.when);
            return;
          }
          this.sending = false;
          this.status("");
          if (status === 409 || status === 410) {
            dialog.hidden = true;
            this.failed(status, json);
          } else {
            fail(json && json.error ? json.error : "That did not work.");
          }
        })
        .catch(() => {
          this.sending = false;
          this.status("");
          fail("Could not schedule. Check your connection and try again.");
        });
    }

    finish(message) {
      this.closed = true;
      window.clearTimeout(this.timer);
      this.panel.remove();
      current = null;
      if (window.mailUi) {
        window.mailUi.toast(message, null);
        window.mailUi.refresh();
      }
    }

    close() {
      this.closed = true;
      window.clearTimeout(this.timer);
      this.panel.remove();
      current = null;
      if (window.mailUi) {
        window.mailUi.refresh();
      }
    }

    requestClose() {
      if (this.sending) {
        return;
      }
      const later = this.$(".compose-later");
      if (later && !later.hidden) {
        later.hidden = true;
        return;
      }
      this.commitRecipients();
      if (!this.unsaved()) {
        this.close();
        return;
      }
      const dialog = this.$(".compose-dialog");
      dialog.hidden = false;
      const first = dialog.querySelector('[data-choice="save"]');
      if (first) {
        first.focus();
      }
    }

    choose(choice) {
      const dialog = this.$(".compose-dialog");
      if (choice === "cancel") {
        dialog.hidden = true;
        return;
      }
      if (choice === "save") {
        // Close and say "Draft saved" only when the draft IS saved: a failed save (the network,
        // a 502 page during a restart, a conflict, an expired session) keeps the panel and its
        // text, hides the question and leaves the reason in the status line.
        const saving = this.gone ? this.saveAsNew() : this.save({ create: true, keepalive: true });
        saving.then((ok) => {
          if (this.closed) {
            return; // the save was a late one and found the message already sent
          }
          if (!ok) {
            dialog.hidden = true;
            return;
          }
          if (window.mailUi) {
            window.mailUi.toast("Draft saved", null);
          }
          this.close();
        });
        return;
      }
      // Don't Save: a draft made in this compose goes; one that was there before stays as saved.
      // A save that is making the draft right now is waited for: its answer is what names the
      // draft, and closing before it lands would leave the draft behind.
      const settled = this.inflight
        ? this.inflight.then(
            () => null,
            () => null,
          )
        : Promise.resolve();
      this.close();
      settled.then(() => {
        if (this.createdHere && this.mid !== null) {
          const params = new URLSearchParams({ mid: String(this.mid) });
          fetch("/mail/compose/discard", {
            method: "POST",
            credentials: "same-origin",
            keepalive: true,
            headers: {
              "Content-Type": "application/x-www-form-urlencoded",
              "X-CSRF-Token": csrfToken(),
            },
            body: params.toString(),
          }).catch(() => {});
        }
      });
    }

    // -- wiring --------------------------------------------------------------------------------

    wire() {
      const panel = this.panel;
      this.editor.addEventListener("input", () => this.changed());
      this.editor.addEventListener("pasteImage", () => this.imageRefused());
      this.editor.getRoot().addEventListener(
        "paste",
        (event) => {
          const data = event.clipboardData;
          const files = data ? Array.from(data.files || []) : [];
          if (files.some((file) => file.type.startsWith("image/"))) {
            event.preventDefault();
            event.stopPropagation();
            this.imageRefused();
          }
        },
        true,
      );
      for (const type of ["dragover", "drop"]) {
        panel.addEventListener(
          type,
          (event) => {
            const transfer = event.dataTransfer;
            if (!transfer || !Array.from(transfer.types || []).includes("Files")) {
              return;
            }
            event.preventDefault();
            event.stopPropagation();
            if (type === "drop") {
              this.attach(transfer.files);
            }
          },
          true,
        );
      }
      panel.addEventListener("input", (event) => {
        if (event.target.matches("#compose-subject, #compose-from")) {
          this.changed();
        }
      });
      panel.addEventListener("change", (event) => {
        if (event.target.matches("#compose-from")) {
          this.changed();
        } else if (event.target.matches('[data-compose="file"]')) {
          this.attach(event.target.files);
          event.target.value = "";
        }
      });
      panel.addEventListener("focusout", (event) => {
        if (!panel.contains(event.relatedTarget) && this.unsaved() && !this.closed) {
          this.save({ keepalive: true });
        }
      });
      this.form.addEventListener("submit", (event) => {
        event.preventDefault();
        this.send();
      });
      panel.addEventListener("click", (event) => this.click(event));
      panel.addEventListener("keydown", (event) => {
        if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey &&
            event.key.toLowerCase() === "s") {
          event.preventDefault();
          this.saveNow();
        } else if (event.key === "Enter" && event.target.matches("#compose-subject, #compose-from")) {
          this.toMessage(event);
        } else {
          this.escape(event);
        }
      });
      for (const input of this.outside(panel.querySelectorAll("[data-chip-input]"))) {
        this.wireChips(input);
      }
      for (const chip of this.outside(panel.querySelectorAll(".chip"))) {
        this.checkChip(chip);
      }
    }

    // Enter in a field of a form presses the form's submit button, and here that is Send: the mail
    // was gone with the text it had, or none. It goes on to the message instead (the recipient
    // fields have an Enter of their own; the one that ends a word in an input method is not ours).
    toMessage(event) {
      if (event.isComposing || event.keyCode === 229) {
        return;
      }
      event.preventDefault();
      this.editor.focus();
    }

    // Escape closes the Send later question, as Cancel does, and leaves the message as it is.
    escape(event) {
      if (event.key !== "Escape") {
        return;
      }
      const dialog = this.$(".compose-later");
      if (dialog && !dialog.hidden) {
        event.preventDefault();
        event.stopPropagation();
        this.later("cancel");
        const button = this.$('[data-compose="later"]');
        if (button) {
          button.focus();
        }
      }
    }

    imageRefused() {
      this.status("Pasted images are not supported. Attach the file instead.");
    }

    click(event) {
      const target = event.target.closest ? event.target.closest("button, [data-choice]") : null;
      if (!target || this.root.contains(target)) {
        return; // the message being written is not part of the panel's controls
      }
      if (target.classList.contains("chip-remove")) {
        const chip = target.closest(".chip");
        const file = target.closest(".compose-file");
        if (chip) {
          chip.remove();
          this.changed();
        } else if (file) {
          this.removeFile(file);
        }
        return;
      }
      const choice = target.getAttribute("data-choice");
      if (choice) {
        this.choose(choice);
        return;
      }
      if (target.hasAttribute("data-later")) {
        this.later(target.getAttribute("data-later"));
        return;
      }
      switch (target.getAttribute("data-compose")) {
        case "save":
          this.saveNow();
          break;
        case "attach":
          this.$("#compose-file").click();
          break;
        case "later":
          this.later("open");
          break;
        case "close":
          this.requestClose();
          break;
        case "expand": {
          const expanded = this.panel.classList.toggle("is-expanded");
          target.setAttribute("aria-pressed", expanded ? "true" : "false");
          target.title = expanded ? "Restore size" : "Expand";
          target.setAttribute("aria-label", target.title);
          break;
        }
        case "undo":
          this.editor.undo();
          break;
        case "redo":
          this.editor.redo();
          break;
        case "format": {
          const bar = this.$(".compose-format");
          bar.hidden = !bar.hidden;
          target.setAttribute("aria-pressed", bar.hidden ? "false" : "true");
          break;
        }
        case "more":
          for (const row of this.panel.querySelectorAll("[data-extra]")) {
            row.hidden = false;
          }
          target.hidden = true;
          this.$('[data-chip-input="cc"]').focus();
          break;
        case "keep":
          this.$(".compose-conflict").hidden = true;
          this.save({ force: true });
          break;
        case "savenew":
          this.saveAsNew();
          break;
        case "reload":
          this.reload();
          break;
        default:
          this.format(target.getAttribute("data-fmt"));
          break;
      }
    }

    reload() {
      const mid = this.mid;
      this.close();
      if (mid !== null && window.htmx) {
        window.htmx.ajax("GET", "/mail/compose?draft=" + mid, { target: "body", swap: "beforeend" });
      }
    }

    format(name) {
      const editor = this.editor;
      switch (name) {
        case "bold":
          editor.bold();
          break;
        case "italic":
          editor.italic();
          break;
        case "underline":
          editor.underline();
          break;
        case "strikethrough":
          editor.strikethrough();
          break;
        case "link": {
          const text = window.prompt("Link address", "https://");
          if (text) {
            const address = /^(https?:\/\/|mailto:)/i.test(text) ? text : "https://" + text;
            editor.makeLink(address);
          }
          break;
        }
        case "bullets":
          editor.makeUnorderedList();
          break;
        case "numbers":
          editor.makeOrderedList();
          break;
        case "quote":
          editor.increaseQuoteLevel();
          break;
        case "clear":
          editor.removeAllFormatting();
          break;
        default:
          return;
      }
      editor.focus();
    }

    // -- recipient chips and suggestions --------------------------------------------------------

    addChip(field, person) {
      const holder = this.panel.querySelector('[data-chips="' + field + '"]');
      const input = holder.querySelector("[data-chip-input]");
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.setAttribute("data-name", person.name);
      chip.setAttribute("data-address", person.address);
      chip.title = person.address;
      const label = document.createElement("span");
      label.className = "chip-label";
      label.textContent = person.name || person.address;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "chip-remove";
      remove.setAttribute("aria-label", "Remove " + (person.name || person.address));
      remove.textContent = "×";
      chip.append(label, remove);
      holder.insertBefore(chip, input);
      this.checkChip(chip);
      return chip;
    }

    checkChip(chip) {
      const bad = !ADDRESS.test(chip.getAttribute("data-address") || "");
      chip.classList.toggle("is-invalid", bad);
      if (bad) {
        chip.title = "Not an e-mail address";
      }
    }

    commit(input) {
      const field = input.getAttribute("data-chip-input");
      const text = input.value;
      input.value = "";
      let added = false;
      for (const entry of splitEntries(text)) {
        this.addChip(field, parseAddress(entry));
        added = true;
      }
      this.hideSuggestions();
      if (added) {
        this.changed();
      }
    }

    wireChips(input) {
      let timer = null;
      input.addEventListener("keydown", (event) => {
        const list = this.$(".compose-suggest");
        const open = !list.hidden;
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          if (open) {
            event.preventDefault();
            this.moveSuggestion(event.key === "ArrowDown" ? 1 : -1);
          }
        } else if (event.key === "Enter" || event.key === "Tab" || event.key === ",") {
          const active = open ? list.querySelector(".is-active") : null;
          if (active && event.key !== ",") {
            event.preventDefault();
            this.pick(input, active);
          } else if (input.value.trim() !== "") {
            event.preventDefault();
            this.commit(input);
          } else if (event.key === "Enter") {
            event.preventDefault();
          }
        } else if (event.key === "Escape") {
          this.hideSuggestions();
        } else if (event.key === "Backspace" && input.value === "") {
          const chips = input.parentNode.querySelectorAll(".chip");
          if (chips.length > 0) {
            chips[chips.length - 1].remove();
            this.changed();
          }
        }
      });
      input.addEventListener("input", () => {
        if (/[,;\n]/.test(input.value)) {
          this.commit(input);
          return;
        }
        window.clearTimeout(timer);
        timer = window.setTimeout(() => this.suggest(input), 150);
      });
      input.addEventListener("blur", () => {
        window.setTimeout(() => {
          if (input.value.trim() !== "" && document.contains(input)) {
            this.commit(input);
          }
        }, 120);
      });
    }

    suggest(input) {
      const text = input.value.trim();
      if (text.length < 1) {
        this.hideSuggestions();
        return;
      }
      fetch("/mail/compose/suggest?q=" + encodeURIComponent(text), { credentials: "same-origin" })
        .then((response) => (response.ok ? response.json() : []))
        .then((found) => {
          if (input.value.trim() !== text || document.activeElement !== input) {
            return;
          }
          this.showSuggestions(input, found);
        })
        .catch(() => this.hideSuggestions());
    }

    showSuggestions(input, found) {
      const list = this.$(".compose-suggest");
      this.hideSuggestions();
      if (found.length === 0) {
        return;
      }
      for (const person of found) {
        const item = document.createElement("li");
        item.className = "compose-suggestion";
        item.id = "compose-suggestion-" + list.children.length;
        item.setAttribute("role", "option");
        item.setAttribute("data-name", person.name);
        item.setAttribute("data-address", person.address);
        const name = document.createElement("span");
        name.className = "suggest-name";
        name.textContent = person.name || person.address;
        item.append(name);
        if (person.name) {
          const address = document.createElement("span");
          address.className = "secondary";
          address.textContent = person.address;
          item.append(address);
        }
        item.addEventListener("mousedown", (event) => {
          event.preventDefault();
          this.pick(input, item);
        });
        list.append(item);
      }
      input.closest(".compose-row").append(list);
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      this.moveSuggestion(1);
    }

    moveSuggestion(step) {
      const items = Array.from(this.$(".compose-suggest").children);
      const current = items.findIndex((item) => item.classList.contains("is-active"));
      const next = (current + step + items.length) % items.length;
      items.forEach((item, index) => {
        item.classList.toggle("is-active", index === next);
        item.setAttribute("aria-selected", String(index === next));
      });
      const active = items[next];
      const input = active.closest(".compose-row").querySelector("[data-chip-input]");
      input.setAttribute("aria-activedescendant", active.id);
      active.scrollIntoView({ block: "nearest" });
    }

    pick(input, item) {
      input.value = "";
      this.addChip(input.getAttribute("data-chip-input"), {
        name: item.getAttribute("data-name") || "",
        address: item.getAttribute("data-address") || "",
      });
      this.hideSuggestions();
      this.changed();
      input.focus();
    }

    hideSuggestions() {
      const list = this.$(".compose-suggest");
      if (list) {
        const input = list.parentElement?.querySelector('[data-chip-input][aria-expanded="true"]');
        if (input) {
          input.setAttribute("aria-expanded", "false");
          input.removeAttribute("aria-activedescendant");
        }
        list.hidden = true;
        list.textContent = "";
      }
    }
  }

  function sizeText(size) {
    if (size < 1024) {
      return size + " bytes";
    }
    if (size < 1024 * 1024) {
      return (size / 1024).toFixed(size >= 10240 ? 0 : 1) + " KB";
    }
    return (size / (1024 * 1024)).toFixed(1) + " MB";
  }

  // ---- one panel at a time -----------------------------------------------------------------------

  let current = null;

  function start(scope) {
    const root = scope && scope.querySelector ? scope : document;
    const panel = root.id === "compose" ? root : root.querySelector("#compose");
    if (!panel || panel.__compose || !window.Squire) {
      return;
    }
    panel.__compose = true;
    current = new Compose(panel);
    window.composePanel = current;
  }

  // A second Compose / Reply / Forward while a message is open focuses the open one.
  document.addEventListener("htmx:beforeRequest", (event) => {
    const path = event.detail && event.detail.pathInfo ? event.detail.pathInfo.requestPath : "";
    if (current && /^\/mail\/compose(\?|$)/.test(path) && document.contains(current.panel)) {
      event.preventDefault();
      current.panel.classList.remove("is-minimized");
      current.status("Finish or close this message before opening another.");
      current.editor.focus();
    }
  });

  document.addEventListener("htmx:afterSettle", (event) => start(event.target));
  document.addEventListener("htmx:load", (event) => start(event.target));
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => start(document));
  } else {
    start(document);
  }

  window.addEventListener("pagehide", () => {
    if (current && current.unsaved() && !current.closed && !current.sending) {
      current.save({ keepalive: true });
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (current && current.unsaved() && !current.closed && !current.sending) {
      event.preventDefault();
    }
  });

  window.composeUi = { parseAddress, formatAddress, splitEntries };
})();
