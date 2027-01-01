/* The star field behind the multiverse map.

   A single canvas painted by requestAnimationFrame: three parallax layers of stars drifting
   slowly, a few nebula blooms that breathe, and the occasional shooting star. Everything is
   seeded from a fixed table so the sky is the same on every load — the map is a place, and a
   place should not be different each time you look at it.

   The canvas is sized to the map box in device pixels, so stars stay sharp on retina screens.
   If a visitor prefers reduced motion the field is painted once and left still. */
(function () {
  "use strict";

  var canvas = document.getElementById("mv-stars");
  if (!canvas || !canvas.getContext) return;
  var box = canvas.closest(".mv-map") || canvas.parentElement;
  if (!box) return;

  var ctx = canvas.getContext("2d");
  var motion = !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  var w = 0, h = 0, dpr = 1;
  var stars = [];
  var blooms = [];
  var shooter = null;
  var shooterAt = 0;
  var last = 0;

  /* A small deterministic generator, so the sky is fixed: the same seed -> the same stars. */
  function rng(seed) {
    var s = seed >>> 0;
    return function () {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    };
  }

  var HUES = [265, 292, 322, 210, 190, 340];

  function build(seed) {
    var rand = rng(seed);
    stars = [];
    blooms = [];
    /* Three layers: far (dim, many), middle, near (bright, few). Depth is also parallax
       speed, so the far layer barely moves and the near layer drifts past. */
    var layers = [
      { n: 150, r: [0.3, 0.9], a: [0.18, 0.5], speed: 2.0 },
      { n: 70, r: [0.6, 1.4], a: [0.35, 0.75], speed: 4.5 },
      { n: 28, r: [1.0, 2.2], a: [0.6, 1.0], speed: 8.0 },
    ];
    layers.forEach(function (layer) {
      for (var i = 0; i < layer.n; i++) {
        stars.push({
          x: rand() * 100,
          y: rand() * 100,
          r: layer.r[0] + rand() * (layer.r[1] - layer.r[0]),
          a: layer.a[0] + rand() * (layer.a[1] - layer.a[0]),
          speed: layer.speed * (0.6 + rand() * 0.8),
          tw: rand() * Math.PI * 2,
          hue: rand() < 0.25 ? HUES[Math.floor(rand() * HUES.length)] : 0,
        });
      }
    });
    for (var b = 0; b < 4; b++) {
      blooms.push({
        x: 10 + rand() * 80,
        y: 10 + rand() * 80,
        r: 18 + rand() * 26,
        hue: HUES[Math.floor(rand() * HUES.length)],
        phase: rand() * Math.PI * 2,
      });
    }
  }

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    w = box.clientWidth || 1;
    h = box.clientHeight || 1;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    canvas.style.width = w + "px";
    canvas.style.height = h + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function draw(now) {
    var t = now / 1000;
    ctx.clearRect(0, 0, w, h);

    /* Nebula blooms: big soft radial washes, breathing slowly. */
    blooms.forEach(function (bl) {
      var cx = bl.x / 100 * w;
      var cy = bl.y / 100 * h;
      var rr = bl.r / 100 * Math.max(w, h) * (0.9 + Math.sin(t * 0.14 + bl.phase) * 0.12);
      var g = ctx.createRadialGradient(cx, cy, 0, cx, cy, rr);
      g.addColorStop(0, "hsla(" + bl.hue + ", 82%, 66%, 0.16)");
      g.addColorStop(0.55, "hsla(" + bl.hue + ", 80%, 60%, 0.05)");
      g.addColorStop(1, "hsla(" + bl.hue + ", 80%, 60%, 0)");
      ctx.fillStyle = g;
      ctx.fillRect(cx - rr, cy - rr, rr * 2, rr * 2);
    });

    /* Stars. Each drifts along x at its depth's speed and twinkles on its own phase. */
    stars.forEach(function (st) {
      if (motion) {
        st.x += (st.speed / w) * 0.55;
        if (st.x > 101) { st.x = -1; }
      }
      var sx = st.x / 100 * w;
      var sy = st.y / 100 * h;
      var twinkle = motion ? (0.72 + Math.sin(t * 1.6 + st.tw) * 0.28) : 1;
      var alpha = st.a * twinkle;
      if (st.hue) {
        ctx.fillStyle = "hsla(" + st.hue + ", 90%, 82%, " + alpha.toFixed(3) + ")";
      } else {
        ctx.fillStyle = "rgba(244, 238, 255, " + alpha.toFixed(3) + ")";
      }
      ctx.beginPath();
      ctx.arc(sx, sy, st.r, 0, Math.PI * 2);
      ctx.fill();
      /* The largest couple of stars get a soft cross flare. */
      if (st.r >= 1.8) {
        ctx.strokeStyle = "rgba(255, 250, 255, " + (alpha * 0.5).toFixed(3) + ")";
        ctx.lineWidth = 0.6;
        ctx.beginPath();
        ctx.moveTo(sx - st.r * 3, sy);
        ctx.lineTo(sx + st.r * 3, sy);
        ctx.moveTo(sx, sy - st.r * 3);
        ctx.lineTo(sx, sy + st.r * 3);
        ctx.stroke();
      }
    });

    /* An occasional shooting star, low and quick across the field. */
    if (motion) {
      if (!shooter && t > shooterAt) {
        shooter = {
          x: 8 + Math.random() * 30,
          y: 6 + Math.random() * 24,
          vx: 34 + Math.random() * 22,
          vy: 14 + Math.random() * 10,
          life: 0,
          span: 0.85,
        };
        shooterAt = t + 7 + Math.random() * 9;
      }
      if (shooter) {
        shooter.life += 1 / 60;
        var p = shooter.life / shooter.span;
        if (p >= 1) {
          shooter = null;
        } else {
          var hx = (shooter.x + shooter.vx * shooter.life) / 100 * w;
          var hy = (shooter.y + shooter.vy * shooter.life) / 100 * h;
          var tx = (shooter.x + shooter.vx * Math.max(0, shooter.life - 0.16)) / 100 * w;
          var ty = (shooter.y + shooter.vy * Math.max(0, shooter.life - 0.16)) / 100 * h;
          var fade = Math.sin(p * Math.PI);
          var grad = ctx.createLinearGradient(tx, ty, hx, hy);
          grad.addColorStop(0, "rgba(200, 180, 255, 0)");
          grad.addColorStop(1, "rgba(255, 250, 255, " + (0.85 * fade).toFixed(3) + ")");
          ctx.strokeStyle = grad;
          ctx.lineWidth = 1.6;
          ctx.beginPath();
          ctx.moveTo(tx, ty);
          ctx.lineTo(hx, hy);
          ctx.stroke();
        }
      }
    }
  }

  function frame(now) {
    if (!last) last = now;
    draw(now);
    if (motion) requestAnimationFrame(frame);
  }

  build(0xC0FFEE);
  resize();
  draw(0);

  var resizeTimer = 0;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      resize();
      draw(performance.now());
    }, 120);
  });

  if (motion) requestAnimationFrame(frame);
})();

/* --------------------------------------------------------------- the camera

   The map is a place, so it can be roamed: drag to move the constellations, wheel or
   pinch to zoom, and the corner buttons do the same for anyone without a trackpad. The
   world plate (`.mv-world`) carries the transform, so the constellation lines stay welded
   to the lights they join; the star canvas behind only shifts a little for parallax. */
(function () {
  "use strict";
  var map = document.getElementById("mv-map");
  var plate = document.getElementById("mv-world");
  if (!map || !plate) return;
  var stars = document.getElementById("mv-stars");

  var MIN = 1, MAX = 3.5, STEP = 1.25, SLACK = 0.18;
  var scale = 1, tx = 0, ty = 0;

  var pointers = new Map();
  var dragging = false, moved = false;
  var dragX = 0, dragY = 0, dragTx = 0, dragTy = 0;
  var pinch = null;

  function clamp() {
    scale = Math.max(MIN, Math.min(MAX, scale));
    var w = map.clientWidth || 1, h = map.clientHeight || 1;
    var padX = w * SLACK, padY = h * SLACK;
    tx = Math.min(padX, Math.max(-(w * (scale - 1)) - padX, tx));
    ty = Math.min(padY, Math.max(-(h * (scale - 1)) - padY, ty));
  }

  function apply(smooth) {
    map.classList.toggle("mv-smooth", !!smooth);
    plate.style.transform = "translate3d(" + tx.toFixed(2) + "px, " + ty.toFixed(2) + "px, 0) scale(" + scale.toFixed(4) + ")";
    plate.style.setProperty("--mv-inv", (1 / scale).toFixed(4));
    if (stars) {
      stars.style.transform = "translate3d(" + (-tx * 0.12).toFixed(2) + "px, " + (-ty * 0.12).toFixed(2) + "px, 0) scale(" + (1 + (scale - 1) * 0.05).toFixed(4) + ")";
    }
  }

  function zoomAt(factor, cx, cy, smooth) {
    var next = Math.max(MIN, Math.min(MAX, scale * factor));
    var k = next / scale;
    tx = cx - (cx - tx) * k;
    ty = cy - (cy - ty) * k;
    scale = next;
    clamp();
    apply(smooth);
  }

  function reset() {
    scale = 1; tx = 0; ty = 0;
    apply(true);
  }

  /* Pointer capture is taken only once a gesture is genuinely a drag or a pinch, never on the
     plain pointerdown. Capturing on pointerdown retargets the pointerup to the map, and the
     browser then fires `click` on the map instead of the world link under the cursor - which
     is exactly the "worlds are not clickable" bug. Leaving the press untouched lets a click
     through to the <a>; the moment movement passes the threshold (or a second finger lands)
     we capture so the rest of the drag keeps tracking outside the map's box. */
  function captureAll() {
    pointers.forEach(function (_pt, id) {
      try { map.setPointerCapture(id); } catch (e) {}
    });
  }

  map.addEventListener("pointerdown", function (ev) {
    if (ev.target && ev.target.closest && ev.target.closest(".mv-cam")) return;
    if (ev.pointerType === "mouse" && ev.button !== 0) return;
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pointers.size === 1) {
      dragging = true; moved = false;
      dragX = ev.clientX; dragY = ev.clientY;
      dragTx = tx; dragTy = ty;
      map.classList.remove("mv-smooth");
    } else if (pointers.size === 2) {
      captureAll();
      var pts = Array.from(pointers.values());
      var rect = map.getBoundingClientRect();
      pinch = {
        dist: Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1,
        midX: (pts[0].x + pts[1].x) / 2 - rect.left,
        midY: (pts[0].y + pts[1].y) / 2 - rect.top,
        scale: scale, tx: tx, ty: ty,
      };
      map.classList.remove("mv-smooth");
      map.classList.add("dragging");
      moved = true;
    }
  });

  map.addEventListener("pointermove", function (ev) {
    if (!pointers.has(ev.pointerId)) return;
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });

    if (pointers.size >= 2 && pinch) {
      var pts = Array.from(pointers.values());
      var rect = map.getBoundingClientRect();
      var dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
      var midX = (pts[0].x + pts[1].x) / 2 - rect.left;
      var midY = (pts[0].y + pts[1].y) / 2 - rect.top;
      var next = Math.max(MIN, Math.min(MAX, pinch.scale * (dist / pinch.dist)));
      var k = next / pinch.scale;
      tx = midX - (pinch.midX - pinch.tx) * k;
      ty = midY - (pinch.midY - pinch.ty) * k;
      scale = next;
      clamp();
      apply(false);
      ev.preventDefault();
      return;
    }

    if (!dragging) return;
    var dx = ev.clientX - dragX, dy = ev.clientY - dragY;
    if (!moved && Math.hypot(dx, dy) > 5) {
      moved = true;
      map.classList.add("dragging");
      /* The gesture is now a real drag: capture so it keeps tracking outside the map box.
         This is the same capture the old code took on every press - which is what broke
         clicking - moved to the point where it is actually needed. */
      captureAll();
    }
    if (!moved) return;
    tx = dragTx + dx;
    ty = dragTy + dy;
    clamp();
    apply(false);
    ev.preventDefault();
  });

  function release(ev) {
    pointers.delete(ev.pointerId);
    if (pointers.size < 2) pinch = null;
    if (pointers.size === 1) {
      /* Lifting one finger of a pinch leaves the other dragging from where it is now. */
      var only = Array.from(pointers.values())[0];
      dragX = only.x; dragY = only.y;
      dragTx = tx; dragTy = ty;
      moved = true; dragging = true;
    }
    if (pointers.size === 0) {
      dragging = false;
      map.classList.remove("dragging");
      /* A drag that ends without a click (released off the map, or the click was swallowed)
         would otherwise leave `moved` set, and the next ordinary click would be eaten by the
         click guard below. The click that follows this pointerup fires before any timer, so
         this only clears the flag when no click came. */
      if (moved) setTimeout(function () { moved = false; }, 0);
    }
  }
  map.addEventListener("pointerup", release);
  map.addEventListener("pointercancel", release);

  /* A drag that lands on a world must not also open it. The click follows the release, so
     the flag is read here and cleared — a later Enter on a link is never eaten. */
  map.addEventListener("click", function (ev) {
    if (!moved) return;
    moved = false;
    ev.preventDefault();
    ev.stopPropagation();
  }, true);

  map.addEventListener("wheel", function (ev) {
    var dy = ev.deltaY * (ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? 400 : 1);
    var rect = map.getBoundingClientRect();
    ev.preventDefault();
    zoomAt(Math.exp(-dy * 0.0015), ev.clientX - rect.left, ev.clientY - rect.top, false);
  }, { passive: false });

  map.addEventListener("dblclick", function (ev) {
    if (ev.target && ev.target.closest && ev.target.closest("a, button")) return;
    var rect = map.getBoundingClientRect();
    zoomAt(STEP, ev.clientX - rect.left, ev.clientY - rect.top, true);
  });

  Array.prototype.slice.call(map.querySelectorAll("[data-mv-zoom]")).forEach(function (btn) {
    btn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var w = (map.clientWidth || 1) / 2, h = (map.clientHeight || 1) / 2;
      var kind = btn.getAttribute("data-mv-zoom");
      if (kind === "in") zoomAt(STEP, w, h, true);
      else if (kind === "out") zoomAt(1 / STEP, w, h, true);
      else reset();
    });
  });

  window.addEventListener("resize", function () { clamp(); apply(false); });

  apply(false);
})();
