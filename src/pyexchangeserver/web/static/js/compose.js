// Compose: drives the panel docked at the bottom right of the Mail pages. Plain script;
// the editor is Squire. Every gesture is a thin layer over a plain POST the server answers without
// a browser (/mail/compose/save, send, attach, attach/remove, discard).
//
// Drafts: the server draft is made when the user pauses for 5 s with something typed; later saves
// come at most every 30 s while typing, and when the panel loses focus, is closed or the page is
// left or put out of sight (a keepalive fetch); a save is sent only when the content changed. Every
// save carries the draft's change number (409: it changed elsewhere) and the page's compose_id
// (Send repeated after a lost answer does not mail twice; a save arriving after the send does not
// re-create the draft).
// A draft changed elsewhere stays as it is there until the user has chosen "Keep mine" or "Reload".
// A draft deleted elsewhere (410) is never made again by itself: the panel says so and offers
// "Save as New Draft". The files it had went with it, and the list says so. The same when the
// message has gone, or waits for its time, in an earlier version than the panel holds (an answer
// that was lost, another window): its files are taken along from that one.
//
// Saves, uploads, removals, Send and Send later take turns (Compose.turn), but for a save while a
// file goes up, which may take minutes: it goes beside it. A file that is not attached although it
// was chosen keeps its line in the list, and Send stops and names it: what the panel shows is what
// goes.
(function () {
  "use strict";

  const SAVE_PAUSE_MS = 5000;
  const SAVE_EVERY_MS = 30000;
  const KEEPALIVE_LIMIT = 60000;
  // The next request waits for the answer to the one before it, so none is waited for without end:
  // an answer this long, after the time a long text takes on a slow line, and an upload as long as
  // something of it moves.
  const ANSWER_MS = 120000;
  const SLOW_LINE = 2; // (bytes in a millisecond)
  const STALL_MS = 60000;
  // What a job in the queue ends with when it has to be done again later.
  const AGAIN = {};
  const ADDRESS = /^[^@\s<>,;"()[\]\\]+@(?:[^@\s<>,;"()[\]\\.]+\.)+[^@\s<>,;"()[\]\\.]{2,}$/;
  const FIELDS = ["to", "cc", "bcc"];
  const NOBODY = "Add at least one recipient.";
  const RENEW = "Choose Save as New Draft first.";
  const UNHOLD = "Choose Cancel sending or Save as New Draft first.";

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  // A POST and its answer: {status, json}. It fails when nothing comes back, or nothing of ours
  // (the error page of a proxy, the sign-in page).
  function post(url, params, keepalive) {
    const read = (response) => (response.status === 204 ? Promise.resolve({}) : response.json());
    const body = params.toString();
    const stop = new AbortController();
    return new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => {
        reject(new Error("no answer"));
        stop.abort();
      }, ANSWER_MS + body.length / SLOW_LINE);
      fetch(url, {
        method: "POST",
        credentials: "same-origin",
        keepalive: !!keepalive && body.length < KEEPALIVE_LIMIT,
        signal: stop.signal,
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRF-Token": csrfToken(),
        },
        body: body,
      })
        .then((response) => read(response).then((json) => ({ status: response.status, json })))
        .then(resolve, reject)
        .finally(() => window.clearTimeout(timer));
    });
  }

  // A name that nothing else has: for an open panel (two windows can have the same draft open, with
  // the same compose_id), and the compose_id of what becomes a message of its own.
  function newId() {
    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  // ---- addresses -----------------------------------------------------------------------------

  // "Ada Lovelace <ada@x.org>", "<ada@x.org>" or "ada@x.org" -> {name, address}; text that is none
  // of these -> {name: "", address: text} (a chip shown as invalid). A name may stand in quotes,
  // and one in quotes may have some of its own: "Ada \"The\" Countess".
  function parseAddress(text) {
    const trimmed = text.trim();
    const angle = /^(?:"((?:[^"\\]|\\.)*)"|"?([^"<]*?)"?)\s*<([^<>]+)>$/.exec(trimmed);
    if (angle) {
      const name = angle[1] === undefined ? angle[2] : angle[1].replace(/\\(.)/g, "$1");
      return { name: name.trim(), address: angle[3].trim() };
    }
    return { name: "", address: trimmed };
  }

  // A name with anything in it that means something in a list of addresses goes in quotes: of
  // "Moor, Ben", "Sales: Anna" and "10:30" a part was lost.
  function formatAddress(person) {
    const name = person.name.replace(/\s+/g, " ").trim();
    if (!name) {
      return person.address;
    }
    const plain = /^[\p{L}\p{M}\p{N} .'_-]+$/u.test(name);
    const written = plain ? name : '"' + name.replace(/["\\]/g, "\\$&") + '"';
    return written + " <" + person.address + ">";
  }

  // What a run ("a@x.org, Bob <b@y.org>; c@z.org") is cut into by the commas and semicolons that
  // are outside angle brackets and quotes.
  function piecesOf(text) {
    const entries = [];
    let current = "";
    let quoted = false;
    let angle = false;
    let escaped = false; // (a backslash in quotes: the next one is a letter like any other)
    for (const ch of text) {
      if (escaped || (quoted && ch === "\\")) {
        escaped = !escaped;
      } else if (ch === '"') {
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
    return entries;
  }

  function splitEntries(text) {
    return piecesOf(text).map((entry) => entry.trim()).filter((entry) => entry !== "");
  }

  // The people in a row of cells, as a spreadsheet puts it on the clipboard. The cells with a name
  // belong to the address after them (Ann | One | ann@x.org), or to the one before, when the row
  // begins with an address. Anything else, and a name without an address, stands for itself.
  function peopleInRow(row) {
    const people = [];
    let names = [];
    let last = null; // in a row that begins with an address: the one that is named next
    const alone = (cells) => people.push(...cells.flatMap(splitEntries).map(parseAddress));
    const cells = row.split("\t").map((cell) => cell.trim()).filter((cell) => cell !== "");
    const addressOf = (cell) => cell.replace(/^<?([^<>]*?)>?[,;]?$/, "$1");
    const isAddress = (cell) => ADDRESS.test(addressOf(cell));
    for (const cell of cells) {
      if (isAddress(cell)) {
        const person = { name: names.join(" "), address: addressOf(cell) };
        people.push(person);
        names = [];
        last = isAddress(cells[0]) ? person : null;
      } else if (cell.includes("@")) {
        alone([...names, cell]);
        names = [];
        last = null;
      } else if (!/\p{L}/u.test(cell)) {
        alone([cell]); // (a number is nobody's name)
      } else if (last) {
        last.name = (last.name + " " + cell).trim();
      } else {
        names.push(cell.replace(/[,;]$/, ""));
      }
    }
    alone(names);
    return people;
  }

  // The people in a text of several lines: rows of cells, or one or more in each line. But a list
  // with its commas may be wrapped anywhere, also inside a name (a header, a mail in plain text):
  // if it is a list of addresses when it is read as one line, it is that one.
  function peopleInText(text) {
    const line = text.replace(/\s*[\r\n]\s*/g, " ").trim(); // (a header is wrapped with a tab, too)
    if (line.includes("\t")) {
      return text.split(/[\r\n]+/).flatMap(peopleInRow);
    }
    // (An address in a name is somebody else's, from a line before, if it is not this one.)
    const isPerson = ({ name, address }) =>
      ADDRESS.test(address) &&
      name.toLowerCase().split(/[\s"'()<>,;:]+/).every(
        (word) => !/.@./.test(word) || word === address.toLowerCase(),
      );
    const listed = splitEntries(line).map(parseAddress);
    const isList = listed.length > 1 || /.@./.test(listed[0]?.name);
    if (isList && listed.every(isPerson)) {
      return listed;
    }
    // Without a comma one line is one person, whose address may stand in the next.
    const lines = text.replace(/^([^@\r\n]*[^@\s])\s*[\r\n]\s*</gm, "$1 <");
    return lines.split(/[\r\n]+/).flatMap(peopleInRow);
  }

  // A key that belongs to the word an input method (Chinese, Japanese) is putting together: Enter
  // takes the word over, Escape takes it back. (Safari says so by the code of the key alone.)
  function composes(event) {
    return event.isComposing || event.keyCode === 229;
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

  // ---- the format bar ------------------------------------------------------------------------------

  // The buttons that switch something on and off again: the tag, what puts it in and what takes it
  // out. (Squire's own bold() only ever adds; a second one nests another <b>.)
  const TOGGLES = {
    bold: ["B", "bold", "removeBold"],
    italic: ["I", "italic", "removeItalic"],
    underline: ["U", "underline", "removeUnderline"],
    strikethrough: ["S", "strikethrough", "removeStrikethrough"],
    bullets: ["UL", "makeUnorderedList", "removeList"],
    numbers: ["OL", "makeOrderedList", "removeList"],
    quote: ["BLOCKQUOTE", "increaseQuoteLevel", "removeQuote"],
  };

  // ---- the panel ---------------------------------------------------------------------------------

  class Compose {
    constructor(panel) {
      this.panel = panel;
      this.defaultTitle = panel.getAttribute("aria-label");
      this.form = panel.querySelector(".compose-form");
      this.composeId = panel.getAttribute("data-compose-id");
      this.page = newId();
      this.step = 0; // the number of the last request
      const mid = panel.getAttribute("data-mid");
      this.mid = mid ? parseInt(mid, 10) : null;
      // The change number after this page's own last load or save, never one that came with a 409.
      const cn = panel.getAttribute("data-cn");
      this.cn = cn ? parseInt(cn, 10) : null;
      this.source = panel.getAttribute("data-source") || "";
      this.sourceId = panel.getAttribute("data-source-id") || "";
      const forward = panel.getAttribute("data-forward-from");
      this.forwardFrom = forward ? parseInt(forward, 10) : null;
      this.cap = parseInt(panel.getAttribute("data-size-cap") || "0", 10);
      // A draft that can be sent as it is and not changed (an encrypted one): the panel has no
      // buttons to change it with.
      this.locked = panel.hasAttribute("data-locked");
      this.timer = null;
      this.lastSaveAt = 0;
      this.jobs = []; // asked for, and not begun
      this.job = null; // the one that runs
      this.beside = null; // the save that runs beside it while a file goes up, and ends before it
      this.uploading = null; // that upload: the number of its request, and what breaks it off
      this.sending = false; // from the press of Send or Schedule to its end
      this.posted = false; // and the request itself is out
      // The message as it went out with it, as long as nobody has said what became of that.
      this.postedAs = null;
      this.closing = null; // the Close, Save that was chosen and waits for something
      this.closed = false;
      // The draft was changed elsewhere: nothing is saved until "Keep mine" or "Reload".
      this.conflict = false;
      this.mine = false; // "Keep mine" was chosen, and no save has got through since
      // The draft was deleted elsewhere, or an earlier version of it has gone: nothing is saved
      // until "Save as New Draft". What the panel says to somebody who tries, or "".
      this.gone = "";
      this.asks = 0; // how often the panel has asked such a question, or got an answer to it
      this.held = null; // the version of the message that waits for its time
      this.unhold = false; // it is to be a draft again, with the next save
      this.lostFiles = 0;
      // An answer was lost: what the draft has now is not known before the answer to a request that
      // was made after that, and so has a higher number than ``lost``.
      this.unsure = false;
      this.lost = 0;
      // The draft was changed since an open message beside the list was shown.
      this.outdated = false;
      this.dropped = []; // files taken off the list that such a draft may have all the same
      this.leaving = []; // the lines of files that were taken off and are not gone yet
      this.objection = ""; // what obstacle() said last
      this.wanted = false; // a draft is to be made even if nothing was typed
      this.hoped = null; // the text in a recipient field that suggestions were asked for
      this.moved = false; // the user went to one of them with the arrow keys
      // "Don't Save" throws away a draft that was made here and never saved on request.
      this.kept = this.mid !== null;
      const options = { addLinks: true };
      if (window.DOMPurify) {
        options.sanitizeToDOMFragment = sanitizeToDOMFragment;
      }
      this.editor = new window.Squire(panel.querySelector("#compose-editor"), options);
      this.root = this.editor.getRoot();
      this.editor.setHTML(panel.querySelector("#compose-initial").value);
      if (this.locked) {
        this.root.setAttribute("contenteditable", "false");
      }
      this.initialKeep = this.forwardKeep().join(",");
      this.savedText = this.text();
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
      };
    }

    text() {
      return JSON.stringify(this.values());
    }

    // The message as the panel shows it, with the files that go along, or wait to go up.
    shown() {
      const files = this.lines().filter((line) => !line.hasAttribute("data-failed"));
      return JSON.stringify([this.text(), files.map(nameOf)]);
    }

    // What is posted now may be what the draft has afterwards, also when the answer is lost or says
    // no: the text of an older save is not the draft's any more. (The answer to a save says it.)
    posting() {
      if (this.text() !== this.savedText) {
        this.savedText = null;
      }
    }

    // Text the draft does not have. The files are no part of it, but for those a forward takes
    // along with its first save. A draft that is gone has nothing.
    unsaved() {
      const files = this.mid === null && this.forwardKeep().join(",") !== this.initialKeep;
      return this.gone !== "" || files || this.text() !== this.savedText;
    }

    // Something is under way, or lost if the page goes now.
    busy() {
      const typing = this.outside(this.panel.querySelectorAll("[data-chip-input]")).some(
        (input) => input.value.trim() !== "",
      );
      return this.sending || this.job !== null || this.jobs.length > 0 || typing || this.unsaved();
    }

    forwardKeep() {
      return this.outside(this.panel.querySelectorAll("[data-forward-number]")).map((item) =>
        item.getAttribute("data-forward-number"),
      );
    }

    // What every request says: the message, this panel and the number of the request, which tell
    // the server this page's own writes from somebody else's, and the draft as the panel knows it.
    stamp() {
      this.step += 1;
      const params = new URLSearchParams({
        compose_id: this.composeId,
        page: this.page,
        step: String(this.step),
      });
      if (this.cn !== null) {
        params.set("cn", String(this.cn));
      }
      if (this.mid !== null) {
        params.set("mid", String(this.mid));
      }
      return params;
    }

    body(extra) {
      const values = this.values();
      const params = this.stamp();
      if (this.uploading) {
        params.set("upload", String(this.uploading.step)); // (this does not overtake it)
      }
      if (this.mine) {
        params.set("force", "1");
      } else if (this.mid !== null && !this.unsaved()) {
        params.set("unchanged", "1"); // (what is stored goes out, as another program wrote it)
      }
      if (this.unhold) {
        params.set("unhold", "1");
      }
      if (this.postedAs !== null && this.postedAs !== this.shown()) {
        params.set("newer", "1"); // (than what may have gone already)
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
      params.set("source_id", this.sourceId);
      if (this.forwardFrom !== null && this.mid === null) {
        params.set("forward", String(this.forwardFrom));
        params.set("forward_keep", this.forwardKeep().join(","));
      }
      for (const [key, value] of Object.entries(extra || {})) {
        params.set(key, value);
      }
      return params;
    }

    status(text) {
      this.$(".compose-status").textContent = text;
    }

    // What a save has to say, but not over "Sending…".
    say(text) {
      if (!this.sending) {
        this.status(text);
      }
    }

    // (a Close that waits for a file goes on saying "Saving…")
    saySaved(note) {
      this.say(this.closing ? "Saving…" : note ? "Draft saved. " + note : "Draft saved");
    }

    refreshTitle() {
      const subject = this.$("#compose-subject").value.trim();
      const title = this.$("#compose-title");
      title.textContent = subject || this.defaultTitle;
    }

    focusStart() {
      if (this.locked) {
        this.$('[data-compose="close"]').focus();
      } else if (this.people("to").length === 0) {
        this.$('[data-chip-input="to"]').focus();
      } else {
        this.editor.moveCursorToStart();
        this.editor.focus();
      }
    }

    // -- one request at a time ------------------------------------------------------------------

    // Every request reads the draft and writes it, so they take turns, and each says what the panel
    // holds when its turn comes. A save goes ``first``, before the files that wait, and beside one
    // that is going up. Send, Send later and Close with Save are "last": they go when nothing else
    // waits. While the panel asks about a draft that was changed or deleted elsewhere nothing else
    // goes, and the files that wait go on after the answer. The promise is that of what ``run`` ends
    // with (false when it breaks).
    turn(kind, run, first) {
      const job = { kind, run };
      job.done = new Promise((resolve) => {
        job.end = resolve;
      });
      this.jobs[first ? "unshift" : "push"](job);
      this.next();
      return job.done;
    }

    // A turn when nothing else waits. That may take minutes while a file goes up: what the panel
    // holds is saved meanwhile.
    atLast(run) {
      const done = this.turn("last", run);
      if (this.uploading) {
        this.save();
      }
      return done;
    }

    // Whether anything stands before a "last" one.
    waiting() {
      return this.jobs.some((job) => job.kind !== "last");
    }

    next() {
      const asking = this.question() !== "";
      if (this.closed || this.beside !== null) {
        return;
      }
      if (this.job !== null) {
        // (what is "last" posts nothing while the panel asks: it says so, and need not wait for that)
        const kind = asking ? "last" : "save";
        this.start("beside", this.uploading && this.jobs.find((job) => job.kind === kind));
        return;
      }
      const ordinary = this.jobs.filter((job) => job.kind !== "last" && !asking);
      const last = this.jobs.filter((job) => job.kind === "last");
      this.start("job", ordinary[0] || last[0]);
    }

    start(place, job) {
      if (!job) {
        return;
      }
      this.jobs.splice(this.jobs.indexOf(job), 1);
      this[place] = job;
      job
        .run()
        .catch(() => false)
        .then((result) => {
          this[place] = null;
          if (result === AGAIN && !this.closed) {
            this.jobs.unshift(job);
          } else {
            job.end(result);
          }
          this.next();
        });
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
      if (this.sending || this.closed || !this.$(".compose-dialog").hidden ||
          !this.$(".compose-later").hidden) {
        return;
      }
      this.commitRecipients();
      const question = this.question();
      if (question) {
        this.status(question);
        return;
      }
      this.kept = true;
      this.wanted = true;
      if (!this.due()) {
        this.status("Draft saved");
        this.showBeside();
        return;
      }
      this.status("Saving…"); // (perhaps not at once: a file may be on its way off the draft)
      this.save().then((ok) => {
        if (ok) {
          this.showBeside();
        }
      });
    }

    // What stands beside the list of the draft is shown again as it is now, or closed when it is no
    // draft any more (``gone``). True when the lists are drawn again with it.
    showBeside(gone) {
      const due = gone || this.outdated;
      const beside = window.mailUi && window.mailUi.draftChanged;
      this.outdated = false;
      return !!due && !!beside && this.mid !== null && beside(this.mid, !!gone);
    }

    changed() {
      this.refreshTitle();
      this.schedule();
    }

    clearTimer() {
      window.clearTimeout(this.timer);
      this.timer = null;
    }

    schedule() {
      if (this.closed || (this.sending && !this.uploading) || this.conflict || this.gone) {
        return;
      }
      if (this.mid === null) {
        this.clearTimer();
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

    // Whether there is anything to save, or to ask after an answer that was lost.
    due() {
      return this.unsaved() || this.mine || this.unsure || (this.mid === null && this.wanted);
    }

    // Save when the turn comes, unless nothing changed. One that waits already will do. A Send
    // takes everything along, so none starts beside it; but it may have to wait for a file.
    save() {
      if (this.closed || (this.sending && !this.uploading) || this.conflict || this.gone) {
        return Promise.resolve(false);
      }
      const waiting = this.jobs.find((job) => job.kind === "save");
      return waiting ? waiting.done : this.turn("save", () => this.store(), true);
    }

    // The save itself. True when the draft has what the panel held, null when no answer came.
    async store(keepalive) {
      this.clearTimer();
      if (!this.due()) {
        if (this.$(".compose-status").textContent === "Saving…") {
          this.saySaved(); // (it was to be saved, and was taken back meanwhile)
        }
        return true;
      }
      const text = this.text();
      this.posting();
      this.say("Saving…");
      const params = this.body();
      const step = this.step;
      try {
        const answer = await post("/mail/compose/save", params, keepalive);
        return this.saved(answer, text, step, params.has("newer"));
      } catch (error) {
        this.lose();
        this.say("Could not save. Will try again.");
        this.schedule();
        return null;
      } finally {
        this.lastSaveAt = Date.now();
      }
    }

    // ``newer``: the save said that the panel was changed since a Send whose answer was lost.
    saved(answer, text, step, newer) {
      const { status, json } = answer;
      if (status === 200 && became(json) && !json.earlier) {
        this.commitRecipients();
        if (this.postedAs === null || this.postedAs === this.shown()) {
          this.finish(became(json));
          return false;
        }
        if (!newer) {
          return this.store(); // (written while this was asked: that did not go, and is told so now)
        }
        // A server that was set back to the version before does not know what that means. Asked
        // again it would say the same, without end.
        json.error = "An earlier version of this message has gone.";
        json.earlier = { mid: null, cn: null, held: false, attachments: [] };
      }
      if (status === 200 && json.ok && !json.earlier) {
        this.mine = false;
        this.unhold = false;
        this.savedText = text;
        this.take(json, step);
        this.saySaved(json.note);
        if (this.unsaved()) {
          this.schedule();
        }
        return true;
      }
      return this.failed(answer, step);
    }

    // An answer did not come.
    lose() {
      this.unsure = true;
      this.lost = this.step;
    }

    // The draft as the answer to the request ``step`` states it. A save and the file it goes beside
    // may be answered the other way round than they were done: what the draft was before the state
    // that is known already is passed over.
    take(json, step) {
      if (json.mid !== this.mid || this.cn === null || json.cn >= this.cn) {
        this.outdated = this.outdated || json.cn !== this.cn;
        this.mid = json.mid;
        this.cn = json.cn;
        this.panel.setAttribute("data-mid", String(json.mid));
        this.showFiles(json.attachments || []);
        this.forwardFrom = null;
      }
      if (step > this.lost) {
        this.unsure = false;
        this.postedAs = null; // (it is a draft: nothing has gone)
        this.dropped = [];
      }
    }

    failed({ status, json }, step) {
      if (json.earlier) {
        this.overtaken(json);
      } else if (status === 409 && json.conflict) {
        this.asks += 1;
        this.conflict = true;
        this.outdated = true;
        this.mid = json.mid || this.mid; // (the answer to the first save may have been lost)
        this.clearTimer();
        this.$(".compose-conflict").hidden = false;
        this.say("");
      } else if (status === 410) {
        this.markGone();
      } else {
        if (json.mid) {
          this.take(json, step); // (a Send that was refused after its save)
        }
        for (const line of this.lines().filter((each) => isLeftOut(each, json.left_out))) {
          this.fail(line, this.noRoom(0) || "not attached"); // (it counts among the others)
        }
        this.say(json.error || "That did not work.");
      }
      return false;
    }

    // What the user has to choose before anything goes, or "".
    question() {
      if (this.gone) {
        return this.gone;
      }
      if (this.conflict) {
        return this.locked ? "Choose Reload first." : "Choose Keep mine or Reload first.";
      }
      return "";
    }

    // The panel's text goes over what was written elsewhere, and what waited goes on.
    keepMine() {
      this.asks += 1;
      this.conflict = false;
      this.$(".compose-conflict").hidden = true;
      this.mine = true;
      this.kept = true;
      return this.turn("save", () => this.store(), true);
    }

    // The server has no such draft any more (deleted on the phone or the Mac, or sent from another
    // tab). What it holds is the truth: no draft, so no files either. Saving or sending from here
    // would make a new message out of the fields alone, WITHOUT the files the panel listed, and
    // could mail it twice; so nothing goes until the user chooses "Save as New Draft".
    markGone() {
      this.showBeside(true);
      for (const line of this.lines().filter(isAttached)) {
        this.fail(line, "deleted with the draft");
        this.lostFiles += 1;
      }
      this.stop(
        "This draft was deleted elsewhere." + (this.locked ? "" : " " + RENEW),
        "This draft was deleted or sent on another device.",
      );
      this.say(this.lostFiles ? "The attachments it had are gone with it." : "");
    }

    // An earlier version of the message has gone, or waits for its time. What is here can go as a
    // message of its own; the files it has are taken along from that version, as from the original
    // of a forward.
    overtaken({ error, earlier }) {
      this.showBeside(true);
      this.dropped.push(...this.leaving.map(fileOf)); // (that version has them still)
      if (this.mid !== null) {
        const files = earlier.attachments.slice();
        for (const line of this.lines().filter(goesAlong)) {
          const own = files.findIndex((file) => isLineOf(line, file));
          const at = own < 0 ? files.findIndex((file) => shows(line, file)) : own;
          if (at < 0) {
            this.fail(line, "not attached");
          } else {
            line.removeAttribute("data-number");
            line.setAttribute("data-forward-number", String(files.splice(at, 1)[0].number));
          }
        }
        this.forwardFrom = earlier.mid;
      }
      this.mid = null;
      this.cn = null;
      this.unhold = false;
      this.held = earlier.held ? earlier : null;
      const cancel = this.$('[data-compose="unhold"]');
      if (cancel) {
        cancel.hidden = !earlier.held;
      }
      this.stop(this.locked ? error : earlier.held ? UNHOLD : RENEW, error);
      this.say("");
    }

    // The version that waits does not go: it is a draft again, and what the panel holds takes its
    // place there. (The answer shows which files it has.)
    cancelSending() {
      this.goOnWith(this.held.mid);
      for (const line of this.lines().filter(isForwarded)) {
        line.setAttribute("data-number", line.getAttribute("data-forward-number"));
        line.removeAttribute("data-forward-number");
      }
      this.cn = this.held.cn;
      this.unhold = true;
      return this.turn("save", () => this.store(), true).then((ok) => {
        if (ok && !this.closed) {
          this.say("Draft saved. It is not scheduled any more.");
        }
        return ok;
      });
    }

    // Nothing goes until the user has chosen: the bar says why, and the panel says ``first`` to
    // whoever tries all the same.
    stop(first, bar) {
      this.asks += 1;
      this.gone = first;
      this.clearTimer();
      this.leaving = [];
      this.$(".compose-gone span").textContent = bar;
      this.$(".compose-gone").hidden = false;
    }

    // What the panel holds is to become a draft of its own.
    renew() {
      this.goOnWith(null);
      this.dropped = [];
      this.composeId = newId();
      this.panel.removeAttribute("data-mid");
    }

    // The question is answered, and the next save is of the draft ``mid``, or makes one (null).
    goOnWith(mid) {
      this.asks += 1;
      this.gone = "";
      this.$(".compose-gone").hidden = true;
      this.mid = mid;
      this.cn = null;
      this.savedText = null;
      this.unsure = false;
      this.mine = false;
      this.postedAs = null;
      this.lostFiles = 0;
      this.wanted = true;
      this.kept = true;
    }

    saveAsNew() {
      const lost = this.lostFiles;
      this.renew();
      return this.turn("save", () => this.store(), true).then((ok) => {
        if (ok && lost && !this.closed) {
          this.say("Saved as a new draft. Its attachments were not kept: attach them again.");
        }
        return ok;
      });
    }

    // -- attachments --------------------------------------------------------------------------
    //
    // A line of the list is a file of the draft (``data-number``), a file of the original that a
    // forward takes along with its first save (``data-forward-number``), a file that waits to go up
    // or is going up (``is-uploading``), or one that is not attached (``data-failed``). A line in
    // red (``is-failed``) says what went wrong and stays until the user has dealt with it.

    lines() {
      return Array.from(this.$(".compose-files").children);
    }

    refreshList() {
      this.$(".compose-files").hidden = this.lines().length === 0;
      // What the panel has said about a file goes when it is not so any more.
      if (this.objection && this.$(".compose-status").textContent === this.objection) {
        this.status(this.obstacle());
      }
    }

    // The line of a file of the draft goes where its number belongs, before all others.
    place(line) {
      const after = (other) => !isAttached(other) || numberOf(other) > numberOf(line);
      this.$(".compose-files").insertBefore(line, this.lines().find(after) || null);
    }

    // The files the draft has now. One that was listed and is not there any more, although nobody
    // took it off here, stays in the list as not attached.
    showFiles(files) {
      const isThere = (line) => files.some((file) => isLineOf(line, file));
      this.leaving = this.leaving.filter(isThere);
      const shown = [...this.leaving, ...this.lines()];
      const missing = this.lines().filter((line) => goesAlong(line) && !isThere(line));
      for (const file of files.filter((each) => !shown.some((line) => isLineOf(line, each)))) {
        const line = this.fileLine(file);
        // (a file of the original has become one of the draft, or a file has another number)
        const old = missing.findIndex((other) => shows(other, file));
        if (old >= 0) {
          missing.splice(old, 1)[0].remove();
        }
        this.place(line);
        if (old < 0) {
          this.arrived(line, file);
        }
      }
      for (const line of missing) {
        if (line.classList.contains("is-failed")) {
          line.remove(); // (it could not be taken off, and is gone all the same)
        } else if (isForwarded(line)) {
          this.fail(line, this.noRoom(sizeOf(line)) || "not attached");
        } else {
          this.fail(line, "removed elsewhere");
        }
      }
      this.refreshList();
    }

    // The draft has a file that was not listed: one that has just gone up, or one that got there
    // with a request whose answer was lost. If it was taken off the list since, it goes; if a line
    // says that it is not attached, or not yet, that line goes.
    arrived(line, file) {
      const at = this.dropped.findIndex((other) => sameFile(other, file));
      if (at >= 0) {
        this.dropped.splice(at, 1);
        this.removeFile(line);
        return;
      }
      const old = this.lines().filter((other) => !goesAlong(other) && shows(other, file));
      if (old.length > 0) {
        (old.find((other) => other.classList.contains("is-uploading")) || old[0]).remove();
      }
    }

    fileLine(file) {
      const line = element("li", "compose-file");
      line.setAttribute("data-number", String(file.number));
      line.setAttribute("data-size", String(file.size));
      const name = element("a", "compose-file-name", file.name || "attachment");
      name.href = "/mail/message/" + this.mid + "/attachment/" + file.number;
      name.target = "_blank";
      name.rel = "noopener";
      const size = element("span", "secondary", sizeText(file.size));
      line.append(name, size, this.removeButton(file.name));
      return line;
    }

    // ``line`` is that of a file which is not in the draft, and says why.
    fail(line, why) {
      const name = nameOf(line);
      line.className = "compose-file is-failed";
      line.removeAttribute("data-number");
      line.removeAttribute("data-forward-number");
      line.setAttribute("data-failed", why);
      line.textContent = "";
      line.append(
        element("span", "compose-file-name", name),
        element("span", "", "— " + why),
        this.removeButton(name),
      );
    }

    removeButton(name) {
      const button = element("button", "chip-remove", "×");
      button.type = "button";
      button.setAttribute("data-remove-file", "");
      button.setAttribute("aria-label", "Remove " + (name || "attachment"));
      return button;
    }

    // Why a file of this size cannot go along with those of the list, or "". (Once the draft is
    // made, a file of the original that is not in it does not count.)
    noRoom(size) {
      const counts = (line) =>
        !line.hasAttribute("data-failed") && (this.mid === null || !isForwarded(line));
      const others = this.lines().filter(counts).reduce((sum, line) => sum + sizeOf(line), 0);
      if (!this.cap || others + size <= this.cap) {
        return "";
      }
      const most = " (" + sizeText(this.cap).replace(".0 ", " ") + " at most)";
      return (size > this.cap ? "too big" : "does not fit") + most;
    }

    attach(files) {
      if (this.locked) {
        this.status("This message cannot be changed here.");
        return;
      }
      for (const file of Array.from(files)) {
        const old = this.lines().find(
          (line) => line.hasAttribute("data-failed") && shows(line, file),
        );
        if (old) {
          old.remove(); // this one takes its place
        }
        this.dropped = this.dropped.filter((other) => !sameFile(other, file));
        const why = this.posted ? "not attached" : this.noRoom(file.size);
        const line = element("li", "compose-file is-uploading");
        line.setAttribute("data-size", String(file.size));
        const progress = document.createElement("progress");
        progress.max = 100;
        progress.value = 0;
        line.append(element("span", "compose-file-name", file.name), progress);
        this.$(".compose-files").append(line);
        if (why) {
          this.fail(line, why);
        } else {
          // (whatever breaks: a line must not go on looking as if its file were on its way)
          this.turn("upload", () =>
            this.upload(file, line).catch(() => this.fail(line, "could not upload")),
          );
        }
      }
      this.refreshList();
    }

    async upload(file, line) {
      if (!line.isConnected) {
        return true; // (the draft has it from a request whose answer was lost)
      }
      if (this.mid === null || this.mine || this.unsure) {
        this.wanted = true; // an attachment needs the draft, and the page has to know how it is
        const saved = await this.store();
        if (this.closed) {
          return false;
        }
        if (!saved) {
          if (this.question()) {
            return AGAIN;
          }
          this.fail(line, "could not upload");
          return false;
        }
        if (!line.isConnected) {
          return true; // (as that answer says)
        }
      }
      const asks = this.asks;
      const sent = this.transfer(file, line.querySelector("progress"));
      const { step } = this.uploading;
      const answer = await sent;
      if (this.beside !== null) {
        await this.beside.done; // (whatever that one hears, it was not said to this one)
      }
      if (answer === null) {
        this.lose();
        this.fail(line, "could not upload");
        this.schedule();
        return false;
      }
      if (answer.status === 200 && answer.json.ok && !this.gone && answer.json.mid === this.mid) {
        this.take(answer.json, step);
        line.remove();
        return true;
      }
      if (this.asks !== asks) {
        return AGAIN; // (a save beside it was told more, and this is about the draft before that)
      }
      if (answer.json.conflict || answer.json.gone) {
        this.failed(answer, step);
        if (this.question()) {
          return AGAIN;
        }
      }
      if (answer.json.mid) {
        this.take(answer.json, step);
      }
      this.fail(line, answer.json.error || "could not upload");
      return false;
    }

    // The upload itself: {status, json}, or null when no answer came.
    transfer(file, progress) {
      return new Promise((resolve) => {
        const data = new FormData();
        for (const [name, value] of this.stamp()) {
          data.append(name, value);
        }
        // The header of the file's own part does not carry a name faithfully (a quote in it goes
        // as %22), so the name goes up in a field of its own.
        data.append("file_name", file.name);
        data.append("file_type", file.type);
        data.append("file", file);
        const request = new XMLHttpRequest();
        let timer = null;
        const end = (answer) => {
          window.clearTimeout(timer);
          this.uploading = null;
          resolve(answer);
        };
        const breakOff = () => {
          end(null);
          request.abort();
        };
        const wait = (ms) => {
          window.clearTimeout(timer);
          timer = window.setTimeout(breakOff, ms);
        };
        request.open("POST", "/mail/compose/attach");
        request.setRequestHeader("X-CSRF-Token", csrfToken());
        request.upload.onprogress = (event) => {
          if (event.lengthComputable) {
            progress.value = Math.round((event.loaded / event.total) * 100);
          }
          wait(event.loaded === event.total ? ANSWER_MS : STALL_MS);
        };
        request.onerror = () => end(null);
        request.onload = () => {
          try {
            end({ status: request.status, json: JSON.parse(request.responseText) });
          } catch (error) {
            end(null); // the error page of a proxy, or the sign-in page
          }
        };
        wait(STALL_MS);
        request.send(data);
        this.uploading = { step: this.step, breakOff };
        this.next(); // (a save that waits)
        if (this.unsaved()) {
          this.schedule();
        }
      });
    }

    removeFile(line) {
      if (line.classList.contains("is-uploading") || (this.posted && goesAlong(line))) {
        return; // (it is on its way with the message)
      }
      line.remove();
      this.refreshList();
      if (isAttached(line)) {
        this.leaving.push(line);
        this.turn("remove", () => this.takeOff(line));
      } else {
        // Not in the draft as far as this page knows: a forwarded file is simply not taken along.
        this.dropped.push(fileOf(line));
        this.changed();
      }
    }

    async takeOff(line) {
      if (!this.unsure || (await this.store())) {
        if (this.closed || !this.leaving.includes(line)) {
          return true; // (the draft does not have it any more, perhaps another with its number)
        }
        const params = this.stamp();
        const step = this.step;
        params.set("number", String(numberOf(line)));
        try {
          const answer = await post("/mail/compose/attach/remove", params);
          if (answer.status === 200 && answer.json.ok) {
            this.take(answer.json, step);
          } else if (answer.json.conflict || answer.json.gone) {
            this.failed(answer, step);
          }
        } catch (error) {
          this.lose();
          this.schedule();
        }
      }
      if (this.closed || !this.leaving.includes(line)) {
        return true;
      }
      if (this.question()) {
        return AGAIN;
      }
      this.leaving = this.leaving.filter((other) => other !== line);
      if (!line.classList.contains("is-failed")) {
        line.classList.add("is-failed");
        const why = element("span", "", "— could not be removed");
        line.insertBefore(why, line.querySelector(".chip-remove"));
      }
      this.place(line);
      this.refreshList();
      return false;
    }

    // Why the message cannot go, or the panel close with "Draft saved": a question that is open, or
    // the first file whose line is red. "" when nothing stands in the way.
    obstacle() {
      this.objection = this.question() || this.missing();
      return this.objection;
    }

    missing() {
      const red = this.lines().filter((line) => line.classList.contains("is-failed"));
      if (red.length === 0) {
        return "";
      }
      const name = "“" + nameOf(red[0]) + "”";
      if (isAttached(red[0])) {
        return name + " could not be removed. Remove it from the list again.";
      }
      if (red.length > 1) {
        const all = name + " and " + (red.length - 1) + " more are not attached. ";
        return all + "Attach them again or remove them from the list.";
      }
      const why = red[0].getAttribute("data-failed");
      if (why.startsWith("too big")) {
        return name + " is " + why + ". Remove it from the list.";
      }
      return why.startsWith("does not fit")
        ? name + " " + why + ". Remove it from the list."
        : name + " is not attached. Attach it again or remove it from the list.";
    }

    // -- send, close ----------------------------------------------------------------------------

    // Why there is nobody to send to, or "".
    unaddressed() {
      if (FIELDS.every((field) => this.people(field).length === 0)) {
        return NOBODY;
      }
      return this.$(".chip.is-invalid") ? "Fix or remove the addresses marked in red." : "";
    }

    // What the panel shows is what goes. So Send and Send later go when everything before them is
    // over, and look then: at a file that did not go up, a draft that was changed elsewhere, an
    // address typed meanwhile. The answer is {status, json}, {why} when nothing was posted, or {}
    // when none came.
    async deliver(url, extra) {
      this.commitRecipients();
      const why = () => this.obstacle() || this.unaddressed();
      if (why()) {
        return { why: why() };
      }
      // The same message may wait already, for another time: it is given the one chosen now.
      const waits = extra.when !== undefined && this.postedAs === this.shown();
      if (this.unsure && !waits && (await this.store()) === null) {
        return {}; // (what the draft has is still not known)
      }
      if (this.closed) {
        return {}; // (that answer said that the message had gone already)
      }
      if (this.waiting() && !this.question()) {
        return AGAIN; // (a file is to go up or to be taken off before this)
      }
      if (why()) {
        return { why: why() };
      }
      const params = this.body(extra);
      this.posted = true;
      this.postedAs = this.shown();
      this.posting();
      try {
        return await post(url, params, true);
      } catch (error) {
        this.lose();
        return {};
      } finally {
        this.posted = false;
      }
    }

    // ``end`` gets that answer, before anything else has its turn. It does not when the panel has
    // closed meanwhile (a save before it found that the message had gone already).
    handOver(url, extra, end) {
      this.sending = true;
      this.closing = null;
      this.clearTimer();
      this.jobs = this.jobs.filter((job) => job.kind !== "save"); // (this takes everything along)
      return this.atLast(async () => {
        const answer = await this.deliver(url, extra).catch(() => ({}));
        if (answer === AGAIN) {
          return AGAIN;
        }
        this.sending = false;
        if (!this.closed) {
          end(answer);
        }
        if (answer.json) {
          this.postedAs = null; // (it is known what became of it)
        }
        return true;
      });
    }

    // A message that did not go is a draft like any other again.
    goOn() {
      if (this.due()) {
        this.schedule();
      }
    }

    async send() {
      if (this.sending || this.closed) {
        return;
      }
      this.commitRecipients();
      const why = this.question() || this.unaddressed() || this.obstacle();
      if (why) {
        this.status(why);
        if (why === NOBODY) {
          this.$('[data-chip-input="to"]').focus();
        }
        return;
      }
      const button = this.$('[data-compose="send"]');
      this.status("Sending…");
      const done = this.handOver("/mail/compose/send", {}, (answer) => {
        if (answer.status === 200 && became(answer.json)) {
          this.finish(became(answer.json));
          return;
        }
        button.disabled = false;
        if (answer.json) {
          this.failed(answer, this.step);
        } else {
          this.status(answer.why || "Could not send. Check your connection and try again.");
        }
        this.goOn();
      });
      button.disabled = true;
      await done;
    }

    // Send later: the dialog asks for a date and time (in the user's zone, which the server reads
    // the text in), and the server saves the draft, checks it can be sent, and holds it.
    async later(action) {
      const dialog = this.$(".compose-later");
      const when = dialog.querySelector('[data-later="when"]');
      const error = dialog.querySelector('[data-later="error"]');
      const refuse = (text) => {
        error.textContent = text;
        error.hidden = false;
        dialog.hidden = false;
        // (while it was hidden, Chromium took the focus from the button that was pressed)
        if ([null, document.body].includes(document.activeElement)) {
          dialog.querySelector('[data-later="go"]').focus();
        }
      };
      if (action === "open") {
        this.commitRecipients();
        if (this.sending) {
          return;
        }
        error.hidden = true;
        dialog.hidden = false;
        when.focus();
        return;
      }
      if (action === "cancel") {
        dialog.hidden = true;
        return;
      }
      if (this.sending) {
        return;
      }
      if (!when.value) {
        refuse("Choose a date and a time.");
        return;
      }
      if (this.unaddressed()) {
        refuse(this.unaddressed());
        return;
      }
      dialog.hidden = true; // (a file may still be going up: the panel shows how far it is)
      error.hidden = true;
      this.status("Scheduling…");
      await this.handOver("/mail/compose/schedule", { when: when.value }, (answer) => {
        if (answer.status === 200 && answer.json.scheduled) {
          this.finish(became(answer.json));
          return;
        }
        if (answer.json && answer.json.sent) {
          this.finish("Not scheduled: the message was sent already");
          return;
        }
        this.status(answer.why || "");
        if (answer.json) {
          this.failed(answer, this.step);
          if (!this.question()) {
            this.status("");
            refuse(answer.json.error || "That did not work.");
          }
        } else if (!answer.why) {
          refuse("Could not schedule. Check your connection and try again.");
        }
        this.goOn();
      });
    }

    finish(message) {
      // What was done to it when it was on its way already is not in it.
      const without = this.lines()
        .filter((line) => !goesAlong(line))
        .map((line) => "“" + nameOf(line) + "”");
      if (this.postedAs !== null && this.postedAs !== this.shown()) {
        without.push("the last changes");
      }
      if (window.mailUi) {
        const all = without.length > 0 ? message + " without " + without.join(", ") : message;
        window.mailUi.toast(all, null);
      }
      this.close(true);
    }

    // ``gone``: with a draft that is none any more.
    close(gone) {
      this.closed = true;
      this.clearTimer();
      this.jobs = [];
      if (this.uploading) {
        this.uploading.breakOff();
      }
      this.panel.remove();
      try {
        this.editor.destroy(); // (it listens on the document, and would keep the whole panel)
      } catch (error) {
        // whatever breaks in there: the panel is closed
      }
      if (current === this) {
        current = null;
      }
      if (!this.showBeside(gone) && window.mailUi) {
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
      if (this.locked || (!this.busy() && !this.unsure && !this.obstacle())) {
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
      this.$(".compose-dialog").hidden = true;
      if (choice === "cancel") {
        if (this.closing) {
          this.closing = null;
          this.status("");
        }
        return;
      }
      if (choice === "save") {
        this.closeSaved();
        return;
      }
      // Don't Save: a draft made in this compose goes; one that was there before, or was saved on
      // request, stays as saved. A save that is making the draft right now is waited for: its
      // answer is what names the draft, and closing before it lands would leave the draft behind.
      const running = this.job === null ? Promise.resolve() : this.job.done;
      this.outdated = this.outdated && this.kept;
      this.close();
      running.then(() => {
        if (!this.kept && this.mid !== null) {
          this.discard();
        }
      });
    }

    // Close and say "Draft saved" only when the draft IS saved, with its files: a failed save (the
    // network, a 502 page during a restart, a conflict, an expired session) or a file that did not
    // go up keeps the panel and its text, and leaves the reason in the status line.
    async closeSaved() {
      if (this.gone) {
        this.renew();
      }
      this.wanted = true;
      this.kept = true;
      this.status("Saving…");
      if (this.closing) {
        return;
      }
      const asked = {};
      this.closing = asked;
      await this.atLast(async () => {
        if (this.closing !== asked) {
          return false; // (it was taken back, or Send was pressed after all)
        }
        const saved = !this.question() && (await this.store());
        if (this.closed || this.closing !== asked) {
          return false;
        }
        if (saved && (this.waiting() || this.due())) {
          return AGAIN;
        }
        this.closing = null;
        const why = this.obstacle();
        if (saved && !why) {
          if (window.mailUi) {
            window.mailUi.toast("Draft saved", null);
          }
          this.close();
        } else if (saved || this.question()) {
          this.status(why); // (else the save has said why)
        }
        return saved;
      });
    }

    discard() {
      post("/mail/compose/discard", this.stamp(), true)
        .then(({ status, json }) => {
          let text = "";
          this.outdated = status === 409;
          this.showBeside(status === 204 || became(json) !== "");
          if (status === 409) {
            text = "Kept in Drafts: it was changed on another device.";
          } else if (json.sent) {
            text = "The message was sent already.";
          } else if (json.scheduled) {
            text = "The message is scheduled for " + json.when + ".";
          }
          if (text && window.mailUi) {
            window.mailUi.toast(text, null);
          }
        })
        .catch(() => {});
    }

    // The page goes. What is not saved is saved now, beside whatever runs or waits.
    leave() {
      if (this.closed || this.posted || this.question()) {
        return;
      }
      this.commitRecipients();
      if (this.unsaved()) {
        this.store(true);
      }
    }

    // The page is out of sight. A phone may drop it later without another word, so what is not
    // saved is saved now. It has its turn all the same: the user may come back in a moment.
    hide() {
      const asks = ".compose-dialog, .compose-later";
      const asking = this.outside(this.panel.querySelectorAll(asks)).some((each) => !each.hidden);
      if (this.closed || this.posted || asking || this.question()) {
        return;
      }
      this.commitRecipients();
      if (!this.unsaved()) {
        return;
      }
      const run = () => this.store(true);
      const waiting = this.jobs.find((job) => job.kind === "save");
      if (waiting) {
        waiting.run = run;
      } else {
        this.turn("save", run, true);
      }
    }

    // -- wiring --------------------------------------------------------------------------------

    wire() {
      const panel = this.panel;
      this.editor.addEventListener("input", () => this.changed());
      this.editor.addEventListener("pathChange", () => this.showFormats());
      this.editor.addEventListener("willPaste", (event) => this.pasted(event.detail));
      this.editor.addEventListener("pasteImage", () => this.imageRefused());
      // (That is for a picture alone. One that was copied as a file has its name beside it, and one
      // out of Word or a web page its place in the text, and Squire takes that. The cells of a
      // spreadsheet have a picture of themselves beside them, and none in the text.)
      this.root.addEventListener("paste", ({ clipboardData }) => {
        const files = Array.from(clipboardData?.files || []);
        const html = clipboardData?.getData("text/html") || "<img>";
        if (/<img\b/i.test(html) && files.some((file) => file.type.startsWith("image/"))) {
          this.imageRefused();
        }
      });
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
        if (!panel.contains(event.relatedTarget) && !this.closed && this.unsaved()) {
          this.save();
        }
      });
      this.form.addEventListener("submit", (event) => {
        event.preventDefault();
        this.send();
      });
      panel.addEventListener("click", (event) => this.click(event));
      panel.addEventListener("mousedown", (event) => {
        // These work on the text: it keeps the focus (and a phone its keyboard). A format that was
        // just switched on would go with it, and Bold and Italic could not be on together.
        const tools = '.compose-format, [data-compose="undo"], [data-compose="redo"]';
        if (event.target.closest?.(tools) && !this.root.contains(event.target)) {
          event.preventDefault();
        }
      });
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
    // fields have an Enter of their own).
    toMessage(event) {
      if (composes(event)) {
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

    // What is copied or dragged from one of our own pages has its look with it: in dark mode light
    // letters on a dark ground. The browser puts that there, nobody chose it, and whoever gets the
    // mail would see those words on a dark bar, and an address as a link to our server. (tokens.css
    // marks our pages; what comes from a mail keeps its colours.)
    pasted({ html, fragment }) {
      if (!/\borphans:\s*3\b/.test(html || "")) {
        return;
      }
      for (const node of fragment.querySelectorAll("*")) {
        node.removeAttribute("style");
        node.removeAttribute("class");
        if (node.nodeName === "A" && node.origin === window.location.origin) {
          node.replaceWith(...node.childNodes);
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
          this.keepMine();
          break;
        case "savenew":
          this.saveAsNew();
          break;
        case "unhold":
          this.cancelSending();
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
      const left = this.lines()
        .filter((line) => !isAttached(line))
        .map((line) => "“" + nameOf(line) + "”");
      this.close();
      if (left.length > 0 && window.mailUi) {
        window.mailUi.toast("Not attached: " + left.join(", "), null);
      }
      if (mid !== null && window.htmx) {
        window.htmx.ajax("GET", "/mail/compose?draft=" + mid, { target: "body", swap: "beforeend" });
      }
    }

    format(name) {
      const editor = this.editor;
      if (TOGGLES[name]) {
        const [, put, take] = TOGGLES[name];
        editor[this.isOn(name) ? take : put]();
      } else if (name === "link") {
        const text = window.prompt("Link address", "https://");
        if (text) {
          const address = /^(https?:\/\/|mailto:)/i.test(text) ? text : "https://" + text;
          editor.makeLink(address);
        }
      } else if (name === "clear") {
        editor.removeAllFormatting();
      } else {
        return;
      }
      editor.focus();
      this.showFormats();
    }

    // Whether the cursor, or all of what is selected, has the format. Of a list in a list it is the
    // inner one.
    isOn(name) {
      const [tag] = TOGGLES[name];
      if (tag === "UL" || tag === "OL") {
        const node = this.editor.getSelection().commonAncestorContainer;
        const list = (node.closest ? node : node.parentNode).closest("ul, ol");
        if (list && this.root.contains(list)) {
          return list.nodeName === tag;
        }
      }
      return this.editor.hasFormat(tag);
    }

    showFormats() {
      for (const button of this.outside(this.panel.querySelectorAll("[data-fmt]"))) {
        const name = button.getAttribute("data-fmt");
        if (TOGGLES[name]) {
          button.setAttribute("aria-pressed", String(this.isOn(name)));
        }
      }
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
        if (composes(event)) {
          return;
        }
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          if (this.suggested(input)) {
            event.preventDefault();
            this.moveSuggestion(event.key === "ArrowDown" ? 1 : -1);
            this.moved = true;
          }
        } else if (["Enter", "Tab", ",", ";"].includes(event.key)) {
          const separator = event.key.length === 1;
          const meant = this.suggested(input) && this.meant(input, separator);
          if (meant) {
            event.preventDefault();
            this.pick(input, meant);
          } else if (separator && piecesOf(input.value + event.key).length === 1) {
            return; // it is a part of the name: "Moor, Ben" <ben@x.org>
          } else if (input.value.trim() !== "") {
            event.preventDefault();
            this.commit(input);
          } else if (event.key === "Enter") {
            event.preventDefault();
          }
        } else if (event.key === "Escape") {
          window.clearTimeout(timer);
          this.hideSuggestions();
        } else if (event.key === "Backspace" && input.value === "") {
          const chips = input.parentNode.querySelectorAll(".chip");
          if (chips.length > 0) {
            chips[chips.length - 1].remove();
            this.changed();
          }
        }
      });
      const typed = (event) => {
        // (a comma that an input method brings with its word is looked at when the word is there)
        if (!event.isComposing && piecesOf(input.value).length > 1) {
          this.commit(input);
          return;
        }
        this.narrow(input);
        window.clearTimeout(timer);
        timer = window.setTimeout(() => this.suggest(input), 150);
      };
      input.addEventListener("input", typed);
      input.addEventListener("compositionend", typed);
      input.addEventListener("paste", (event) => {
        // One line of text goes into the field. Of several the browser would make one there.
        const text = event.clipboardData ? event.clipboardData.getData("text/plain") : "";
        if (/[\t\r\n]/.test(text.trim())) {
          event.preventDefault();
          this.paste(input, text);
        }
      });
      input.addEventListener("blur", () => {
        window.setTimeout(() => {
          // (Whoever is back in the field by then goes on with the address that was begun.)
          const back = document.activeElement === input && document.hasFocus();
          if (!back && input.value.trim() !== "" && document.contains(input)) {
            this.commit(input);
          }
        }, 120);
      });
    }

    // Lines and cells become people at once; what stood in the field beside them is one more.
    paste(input, text) {
      const field = input.getAttribute("data-chip-input");
      const before = input.value.slice(0, input.selectionStart);
      const after = input.value.slice(input.selectionEnd);
      input.value = "";
      const people = [before, text, after].flatMap((part) => peopleInText(part));
      for (const person of people) {
        this.addChip(field, person);
      }
      this.hideSuggestions();
      this.changed();
    }

    // The list of suggestions, if it is open for this field.
    suggested(input) {
      const list = this.$(".compose-suggest");
      return !list.hidden && list.parentNode === input.closest(".compose-row") ? list : null;
    }

    // The suggestion that Enter, Tab or a ``separator`` takes, or none: then it is what was typed.
    // Whoever moved to one with the arrow keys means that one, and a part of a name means the first.
    // An address is meant as it stands: ann@example.net is not joann@example.net. What there is of
    // one so far is its beginning. (ann@mail.test looks whole, and is the beginning of
    // ann@mail.test.example all the same: another part of the domain is still to come. Not where
    // it ends as most addresses do: ann@example.com is not ann@example.com.test.)
    meant(input, separator = false) {
      const items = Array.from(this.$(".compose-suggest").children);
      if (this.moved) {
        return items.find((item) => item.classList.contains("is-active"));
      }
      const typed = input.value.trim().toLowerCase();
      const address = (item) => item.getAttribute("data-address").toLowerCase();
      const same = items.find((item) => address(item) === typed); // (it has a name)
      if (separator || same) {
        return same;
      }
      if (typed.indexOf("@") <= 0) {
        return items[0];
      }
      const whole = ADDRESS.test(parseAddress(typed).address);
      const ends = whole && /\.(com|net|org|edu|gov|info)$/.test(typed);
      const begins = (text) =>
        text.startsWith(typed) && !ends && (!whole || text.slice(typed.length).includes("."));
      return items.find((item) => [address(item), ...alsoOf(item)].some(begins));
    }

    suggest(input) {
      const text = input.value.trim();
      this.hoped = text;
      if (text === "") {
        this.hideSuggestions();
        return;
      }
      fetch("/mail/compose/suggest?q=" + encodeURIComponent(text), { credentials: "same-origin" })
        .then((response) => (response.ok ? response.json() : []))
        .then((found) => {
          // Not for a text that has changed since, after Escape, or while the user is choosing.
          const wanted = input.value.trim() === text && this.hoped === text && !this.moved;
          if (wanted && document.activeElement === input) {
            this.showSuggestions(input, found);
          }
        })
        .catch(() => {});
    }

    // The suggestions belong to what stands in the field. Those that do not fit it any more go with
    // the key that changed it; the others stay until the new ones come, a moment later.
    narrow(input) {
      const list = this.suggested(input);
      const words = input.value.toLowerCase().split(/[\s,;]+/).filter((word) => word !== "");
      const fits = (item) => {
        const shown = item.getAttribute("data-name") + " " + item.getAttribute("data-address");
        const text = [shown.toLowerCase(), ...alsoOf(item)].join(" ");
        return words.length > 0 && words.every((word) => text.includes(word));
      };
      for (const item of Array.from(list ? list.children : []).filter((each) => !fits(each))) {
        item.remove();
      }
      if (list && list.children.length > 0) {
        this.markMeant(input);
      } else {
        this.hideSuggestions();
      }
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
        item.setAttribute("data-also", (person.also || []).join("\n"));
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
      this.markMeant(input);
    }

    // The one that is marked is the one that Enter takes. There may be none.
    markMeant(input) {
      this.moved = false;
      this.mark(this.meant(input));
    }

    moveSuggestion(step) {
      const items = Array.from(this.$(".compose-suggest").children);
      const current = items.findIndex((item) => item.classList.contains("is-active"));
      const from = current === -1 && step < 0 ? 0 : current;
      this.mark(items[(from + step + items.length) % items.length]);
    }

    mark(active) {
      const list = this.$(".compose-suggest");
      for (const item of Array.from(list.children)) {
        item.classList.toggle("is-active", item === active);
        item.setAttribute("aria-selected", String(item === active));
      }
      const input = list.closest(".compose-row").querySelector("[data-chip-input]");
      if (active) {
        input.setAttribute("aria-activedescendant", active.id);
        active.scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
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
      this.moved = false;
      this.hoped = null;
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

  // What else a suggestion was found by: a File As, another address of the same person.
  function alsoOf(item) {
    return item.getAttribute("data-also").toLowerCase().split("\n").filter((text) => text !== "");
  }

  // What an answer says of a message that is no draft any more, or "".
  function became(json) {
    if (json.sent) {
      return "Message sent";
    }
    return json.scheduled ? "Scheduled for " + json.when : "";
  }

  // ---- the lines of the file list ---------------------------------------------------------------

  function element(tag, className, text) {
    const made = document.createElement(tag);
    if (className) {
      made.className = className;
    }
    if (text) {
      made.textContent = text;
    }
    return made;
  }

  function nameOf(line) {
    return line.querySelector(".compose-file-name").textContent;
  }

  function sizeOf(line) {
    return Number(line.getAttribute("data-size"));
  }

  function fileOf(line) {
    const file = { name: nameOf(line), size: sizeOf(line) };
    if (isForwarded(line)) {
      file.forwarded = Number(line.getAttribute("data-forward-number"));
    }
    return file;
  }

  function isAttached(line) {
    return line.hasAttribute("data-number");
  }

  function numberOf(line) {
    return Number(line.getAttribute("data-number"));
  }

  function isForwarded(line) {
    return line.hasAttribute("data-forward-number");
  }

  // The answer says which files of the original cannot go along with a forward.
  function isLeftOut(line, numbers) {
    const number = Number(line.getAttribute("data-forward-number"));
    return isForwarded(line) && (numbers || []).includes(number);
  }

  function goesAlong(line) {
    return isAttached(line) || isForwarded(line);
  }

  // The numbers of two files in the original of a forward tell which they are. Where one has none
  // (the draft was made by a request whose answer was lost), the name and the size have to do.
  function sameFile(one, other) {
    if (one.forwarded !== undefined && other.forwarded !== undefined) {
      return one.forwarded === other.forwarded;
    }
    return (one.name || "attachment") === (other.name || "attachment") && one.size === other.size;
  }

  // (a panel from a server that has been set back to an older version states no sizes)
  function shows(line, file) {
    const size = line.hasAttribute("data-size") ? sizeOf(line) : file.size;
    return sameFile({ ...fileOf(line), size }, file);
  }

  function isLineOf(line, file) {
    return isAttached(line) && numberOf(line) === file.number && shows(line, file);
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

  // Back changes the page and leaves the panel (components.js). On a phone the panel is over all of
  // it (mail.css), and nothing would be seen to happen: there Back does what its x does.
  document.addEventListener("htmx:historyRestore", () => {
    if (current && window.matchMedia("(max-width: 860px)").matches) {
      current.requestClose();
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
    if (current) {
      current.leave();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (current && document.visibilityState === "hidden") {
      current.hide();
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (current && current.busy()) {
      event.preventDefault();
    }
  });

  window.composeUi = { parseAddress, formatAddress, splitEntries };
})();
