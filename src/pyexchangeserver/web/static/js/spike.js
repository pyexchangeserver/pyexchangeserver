// Development spike (/dev/spike, only on a PYEXCHANGE_WEB_DEV instance): proves that htmx, its
// SSE extension, DOMPurify and Squire load and run under the page's Content-Security-Policy.
// Open the browser console: it must stay empty of CSP violations.

const SAMPLE_HTML =
  "<div><b>Bold text</b>, <i>italic</i> and " +
  '<span style="color: #c0392b">a coloured span with an inline style</span>.</div>' +
  "<ul><li>First item</li><li>Second item</li></ul>" +
  '<div>A <a href="https://example.com/">link</a>.</div>';

function report(text) {
  const out = document.getElementById("spike-status");
  out.textContent += text + "\n";
}

window.addEventListener("DOMContentLoaded", () => {
  report("htmx: " + (window.htmx ? "loaded " + window.htmx.version : "MISSING"));
  report("htmx-config applied: selfRequestsOnly=" + (window.htmx ? htmx.config.selfRequestsOnly : "n/a") + ", allowEval=" + (window.htmx ? htmx.config.allowEval : "n/a"));
  report("DOMPurify: " + (window.DOMPurify && DOMPurify.isSupported ? "loaded " + DOMPurify.version : "MISSING"));
  report("Squire: " + (window.Squire ? "loaded" : "MISSING"));
  if (!window.Squire) {
    return;
  }
  const editor = new Squire(document.getElementById("spike-editor"));
  editor.setHTML(SAMPLE_HTML);
  document.getElementById("spike-bold").addEventListener("click", () => editor.bold());
  document.getElementById("spike-italic").addEventListener("click", () => editor.italic());
  document.getElementById("spike-html").addEventListener("click", () => report("HTML: " + editor.getHTML()));
});

document.body.addEventListener("htmx:afterSwap", () => report("htmx swap done"));
