// Copy buttons: <button data-copy="text">. Works with no framework; without JavaScript the text
// beside the button can still be selected by hand.
document.addEventListener("click", (event) => {
  const target = event.target;
  if (!(target instanceof Element)) {
    return;
  }
  const button = target.closest("button[data-copy]");
  if (!button) {
    return;
  }
  const text = button.getAttribute("data-copy") || "";
  const done = () => {
    const before = button.textContent;
    button.textContent = "Copied";
    setTimeout(() => {
      button.textContent = before;
    }, 1500);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, () => {});
  }
});
