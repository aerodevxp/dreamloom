/* Drag to reorder the section list, and the ↑ / ↓ buttons for people who would rather not.

   Both write the same thing: the `order` hidden inputs, in document order. Nothing is saved
   until the form is posted, so a drag is free to get wrong. Buttons move one row and are the
   keyboard path, since a native drag is unreachable from the keyboard. */
(function () {
  const list = document.getElementById("sections");
  if (!list) return;

  let dragged = null;

  list.addEventListener("dragstart", (e) => {
    const item = e.target.closest(".section-item");
    if (!item) return;
    dragged = item;
    item.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
  });

  list.addEventListener("dragend", () => {
    if (dragged) dragged.classList.remove("dragging");
    dragged = null;
  });

  list.addEventListener("dragover", (e) => {
    const over = e.target.closest(".section-item");
    if (!dragged || !over || over === dragged) return;
    e.preventDefault();
    const box = over.getBoundingClientRect();
    const after = e.clientY > box.top + box.height / 2;
    list.insertBefore(dragged, after ? over.nextSibling : over);
  });

  list.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-move]");
    if (!btn) return;
    const item = btn.closest(".section-item");
    if (!item) return;
    const step = Number(btn.dataset.move);
    if (step < 0 && item.previousElementSibling) {
      list.insertBefore(item, item.previousElementSibling);
    } else if (step > 0 && item.nextElementSibling) {
      list.insertBefore(item.nextElementSibling, item);
    }
    const box = item.querySelector("textarea");
    if (box) box.focus();
  });
})();
