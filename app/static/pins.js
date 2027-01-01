// Pinned-cast banner sizing: for each possible row count the largest square tile that
// fits is computed, and the row count yielding the biggest tile wins. Rows are balanced —
// a count that does not divide evenly puts the odd face on the top row — and every row is
// centred on its own width, so a short row sits under the middle of the banner rather than
// snapping to a shared grid column. Tiles get an explicit size and position, so nothing
// overflows the fixed 26vh banner and nothing overlaps.
(function () {
  "use strict";
  var rail = document.getElementById("cast-pin");
  if (!rail) return;
  var FLOOR = 8; // smallest tile worth drawing, px

  function relayout() {
    var faces = Array.prototype.slice.call(rail.querySelectorAll(".cast-pin-face"));
    var n = faces.length;
    if (!n) return;
    rail.style.removeProperty("display");
    faces.forEach(function (f) {
      f.style.removeProperty("position");
      f.style.removeProperty("left");
      f.style.removeProperty("top");
      f.style.removeProperty("width");
      f.style.removeProperty("height");
    });

    var cs = getComputedStyle(rail);
    var rowGap = parseFloat(cs.rowGap) || 0;
    var colGap = parseFloat(cs.columnGap) || 0;
    var w = rail.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
    var h = rail.clientHeight - (parseFloat(cs.paddingTop) || 0) - (parseFloat(cs.paddingBottom) || 0);
    if (!w || !h) return;

    var best = null;
    for (var rows = 1; rows <= n; rows++) {
      var base = Math.floor(n / rows);
      var extra = n % rows;
      if (!base) continue;
      var cols = base + (extra ? 1 : 0);
      var size = Math.min(
        (w - (cols - 1) * colGap) / cols,
        (h - (rows - 1) * rowGap) / rows
      );
      if (!best || size > best.size) {
        best = { rows: rows, cols: cols, base: base, extra: extra, size: size };
      }
    }
    if (!best) return;

    var size = Math.max(FLOOR, Math.floor(best.size));
    rail.style.display = "grid";
    rail.style.gridTemplateColumns = "repeat(" + best.cols + ", " + size + "px)";
    rail.style.gridAutoRows = size + "px";
    rail.style.justifyContent = "center";
    rail.style.alignContent = "center";

    var i = 0;
    for (var r = 0; r < best.rows; r++) {
      var count = best.base + (r === 0 ? best.extra : 0);
      var offset = Math.floor((best.cols - count) / 2);
      for (var c = 0; c < count; c++) {
        var f = faces[i++];
        if (!f) break;
        f.style.width = size + "px";
        f.style.height = size + "px";
        f.style.gridRow = String(r + 1);
        f.style.gridColumn = String(offset + c + 1);
      }
    }
  }

  if ("ResizeObserver" in window) new ResizeObserver(relayout).observe(rail);
  if ("MutationObserver" in window) new MutationObserver(relayout).observe(rail, { childList: true });
  window.addEventListener("resize", relayout);
  relayout();
})();
