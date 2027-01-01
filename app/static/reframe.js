/* Square re-frame for an avatar.

   An upload is stored exactly as given, so a portrait sitting off to one side of a wide
   picture shows off-centre everywhere the face is drawn — the chat beats, the cast pin, the
   big avatar on the entity page. This opens the current avatar inside a square viewport,
   lets it be dragged and zoomed under that square, and posts the crop back through the same
   upload route. What is stored afterwards really is the square, so nothing downstream has to
   know about a frame at all — including the generation path, which feeds the stored file
   back to the image model as a reference.

   The geometry lives in two units: the viewport in CSS pixels, the picture in natural
   pixels, with `s` the scale between them. A drag moves the picture by CSS pixels; the
   rectangle drawn to the canvas is read back in natural pixels through `s`, so what the
   viewport shows is exactly what gets saved. Offsets are clamped on every change, so the
   square can never wander off the picture and expose background in the crop.

   The controls are a drag, arrow keys on the focused stage (the keyboard path, since a
   drag is unreachable from one), the zoom slider, and the wheel over the stage. Zoom is
   anchored at the pointer or the centre rather than the corner, so bringing a face in
   closer pulls it toward the middle instead of flinging it out of frame. */
(function () {
  const trigger = document.querySelector("[data-reframe]");
  if (!trigger) return;

  const block = trigger.closest(".avatar-block");
  const dialog = block && block.querySelector("[data-reframe-dialog]");
  if (!dialog) return;

  const action = dialog.dataset.action;
  const src = dialog.dataset.src;
  const stage = dialog.querySelector(".reframe-stage");
  const img = dialog.querySelector(".reframe-stage img");
  const zoomInput = dialog.querySelector(".reframe-zoom input");
  const cancelBtn = dialog.querySelector("[data-reframe-cancel]");
  const saveBtn = dialog.querySelector("[data-reframe-save]");
  if (!stage || !img || !zoomInput || !cancelBtn || !saveBtn) return;

  const OUT = 512;      // side of the saved square, in pixels
  const MAX_ZOOM = 4;   // 1 = the tightest square that covers the frame; 4 = four times tighter

  let nw = 0, nh = 0;   // natural size of the picture
  let view = 0;         // side of the square stage, in CSS px
  let zoom = 1;         // multiplier over the cover scale
  let s = 1;            // effective scale: CSS px per natural px
  let ox = 0, oy = 0;   // picture's top-left relative to the stage, in CSS px
  let busy = false;
  let drag = null;

  function coverScale() {
    return Math.max(view / nw, view / nh);
  }

  function clampOffsets() {
    const w = nw * s, h = nh * s;
    ox = Math.min(0, Math.max(view - w, ox));
    oy = Math.min(0, Math.max(view - h, oy));
  }

  function render() {
    img.style.transform = "translate(" + ox + "px, " + oy + "px) scale(" + s + ")";
  }

  function centerNatural() {
    return { x: (view / 2 - ox) / s, y: (view / 2 - oy) / s };
  }

  /* Measure the stage and lay the picture out against it. On the first measure there is no
     previous framing to keep, so the picture is centred; after a resize the natural point
     that sat under the middle stays under the middle, so the framing survives a rotating
     phone or a widened window. */
  function relayout() {
    const next = stage.clientWidth;
    if (!next || !nw || !nh) return;
    const held = view && s ? centerNatural() : null;
    view = next;
    s = coverScale() * zoom;
    if (held) {
      ox = view / 2 - held.x * s;
      oy = view / 2 - held.y * s;
    } else {
      ox = (view - nw * s) / 2;
      oy = (view - nh * s) / 2;
    }
    clampOffsets();
    render();
  }

  function applyZoom(next, anchor) {
    const at = anchor || { x: view / 2, y: view / 2 };
    const nx = (at.x - ox) / s;
    const ny = (at.y - oy) / s;
    zoom = Math.min(MAX_ZOOM, Math.max(1, next));
    s = coverScale() * zoom;
    ox = at.x - nx * s;
    oy = at.y - ny * s;
    clampOffsets();
    zoomInput.value = zoom.toFixed(2);
    render();
  }

  function stagePoint(e) {
    const r = stage.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }

  /* ----- drag ----- */

  stage.addEventListener("pointerdown", (e) => {
    if (busy) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY, ox, oy };
    stage.setPointerCapture(e.pointerId);
    stage.classList.add("dragging");
    e.preventDefault();
  });

  stage.addEventListener("pointermove", (e) => {
    if (!drag || drag.id !== e.pointerId) return;
    ox = drag.ox + (e.clientX - drag.x);
    oy = drag.oy + (e.clientY - drag.y);
    clampOffsets();
    render();
  });

  function endDrag(e) {
    if (!drag || drag.id !== e.pointerId) return;
    drag = null;
    stage.classList.remove("dragging");
    if (stage.hasPointerCapture && stage.hasPointerCapture(e.pointerId)) {
      stage.releasePointerCapture(e.pointerId);
    }
  }
  stage.addEventListener("pointerup", endDrag);
  stage.addEventListener("pointercancel", endDrag);

  /* ----- keyboard: arrows nudge the viewport, like scrolling a picture inside a frame ----- */

  stage.addEventListener("keydown", (e) => {
    if (busy) return;
    const step = e.shiftKey ? Math.max(12, view * 0.1) : Math.max(4, view * 0.025);
    const moves = {
      ArrowLeft: [step, 0],
      ArrowRight: [-step, 0],
      ArrowUp: [0, step],
      ArrowDown: [0, -step],
    };
    const move = moves[e.key];
    if (!move) return;
    e.preventDefault();
    ox += move[0];
    oy += move[1];
    clampOffsets();
    render();
  });

  /* ----- zoom: slider, and the wheel over the stage anchored at the pointer ----- */

  zoomInput.addEventListener("input", () => {
    if (busy) return;
    applyZoom(Number(zoomInput.value));
  });

  stage.addEventListener(
    "wheel",
    (e) => {
      if (busy) return;
      e.preventDefault();
      const factor = Math.exp(-e.deltaY * 0.0015);
      applyZoom(zoom * factor, stagePoint(e));
    },
    { passive: false }
  );

  /* ----- open, load, save ----- */

  function load() {
    return new Promise((resolve, reject) => {
      const done = () => {
        nw = img.naturalWidth;
        nh = img.naturalHeight;
        if (!nw || !nh) {
          reject(new Error("empty image"));
          return;
        }
        resolve();
      };
      if (img.getAttribute("src") === src && img.complete && img.naturalWidth) {
        done();
        return;
      }
      img.addEventListener("load", done, { once: true });
      img.addEventListener("error", () => reject(new Error("load failed")), { once: true });
      img.src = src;
    });
  }

  function setBusy(on) {
    busy = on;
    saveBtn.disabled = on;
    cancelBtn.disabled = on;
    zoomInput.disabled = on;
    saveBtn.textContent = on ? "Saving…" : "Save square";
  }

  async function open() {
    zoom = 1;
    zoomInput.value = "1";
    view = 0;
    s = 1;
    drag = null;
    stage.classList.remove("dragging");
    if (!dialog.open) dialog.showModal();
    try {
      await load();
    } catch (err) {
      dialog.close();
      if (typeof window.toast === "function") window.toast("Could not open the avatar", "error");
      return;
    }
    relayout();
  }

  async function save() {
    if (busy || !nw || !nh || !view || !s) return;
    /* The square, in natural pixels: its top-left is where the stage's origin falls in the
       picture, and its side is the viewport measured through the same scale. */
    const cropX = (0 - ox) / s;
    const cropY = (0 - oy) / s;
    const side = Math.min(view / s, nw, nh);

    const canvas = document.createElement("canvas");
    canvas.width = OUT;
    canvas.height = OUT;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      if (typeof window.toast === "function") window.toast("Could not build the crop", "error");
      return;
    }
    ctx.imageSmoothingQuality = "high";
    /* Clamp the read inside the source, absorbing the float epsilon that can push the
       covering square a hair past the picture's edge. */
    const sx = Math.min(Math.max(cropX, 0), Math.max(0, nw - side));
    const sy = Math.min(Math.max(cropY, 0), Math.max(0, nh - side));
    ctx.drawImage(img, sx, sy, side, side, 0, 0, OUT, OUT);

    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!blob) {
      if (typeof window.toast === "function") window.toast("Could not build the crop", "error");
      return;
    }

    setBusy(true);
    try {
      const data = new FormData();
      data.append("file", blob, "avatar-square.png");
      const r = await fetch(action, { method: "POST", body: data, credentials: "same-origin" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      /* The upload route answers with a redirect back to this page, so the reload below is
         the same landing the plain Upload button gives; it is what swaps the new file in. */
      location.reload();
    } catch (err) {
      setBusy(false);
      if (typeof window.toast === "function") {
        window.toast("Not saved — " + err.message, "error");
      }
    }
  }

  trigger.addEventListener("click", (e) => {
    e.preventDefault();
    open();
  });

  cancelBtn.addEventListener("click", () => {
    if (!busy) dialog.close();
  });

  saveBtn.addEventListener("click", save);

  /* Esc during a save must not drop the dialog out from under an in-flight request. */
  dialog.addEventListener("cancel", (e) => {
    if (busy) e.preventDefault();
  });

  /* A click on the backdrop closes; a click on the dialog's own padding does not. Native
     modal dialogs report the backdrop as a click on the dialog itself, so the coordinates
     are what tell the two apart. */
  dialog.addEventListener("click", (e) => {
    if (e.target !== dialog || busy) return;
    const r = dialog.getBoundingClientRect();
    const inside =
      e.clientX >= r.left && e.clientX <= r.right &&
      e.clientY >= r.top && e.clientY <= r.bottom;
    if (!inside) dialog.close();
  });

  window.addEventListener("resize", () => {
    if (dialog.open) relayout();
  });
})();
