// Shared behaviour of every page. Plain script, no framework.

// Every htmx request carries the session's CSRF token (the server renders it into a
// <meta name="csrf-token"> once a user is signed in; sign-in pages have none).
document.addEventListener("htmx:configRequest", (event) => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  if (meta && meta.content) {
    event.detail.headers["X-CSRF-Token"] = meta.content;
  }
});

// A signed-in page whose <meta name="user-timezone"> is empty (the user has no stored zone yet)
// tells the server the browser's zone, once; the next page then carries it.
(function reportTimeZone() {
  const csrf = document.querySelector('meta[name="csrf-token"]');
  const stored = document.querySelector('meta[name="user-timezone"]');
  if (!csrf || !csrf.content || (stored && stored.content)) {
    return;
  }
  let zone = "";
  try {
    zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch (error) {
    return;
  }
  if (!zone) {
    return;
  }
  const select = document.querySelector("#account-zone");
  if (select?.options && Array.from(select.options).some(option => option.value === zone)) {
    select.value = zone;
  }
  fetch("/prefs/timezone", {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      "X-CSRF-Token": csrf.content,
    },
    body: new URLSearchParams({ timezone: zone }).toString(),
  })
    .then((response) => {
      if (response.status === 204 && stored) {
        stored.content = zone;
      }
    })
    .catch(() => {});
})();
