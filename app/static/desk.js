/* The TVA desk — an interactive timeline rail with a case file for the world page.

   Geometry comes from the server (window.TVA_GRAPH: lanes, scene hexes, world-entry
   diamonds); richer per-scene text comes from window.TVA_ARC. Nothing here talks to the
   server — picking an event opens its detail sheet, picking a line fills the case file.

   Every event shows its parsed date under the hexagon. Zooming the rail out (the EVENT /
   DAY / WEEK / MONTH / YEAR chips, or Ctrl + wheel) collapses events that share a bucket
   into one bundle node carrying the count and the date range; bundles open a sheet that
   lists what is inside so a single event can still be picked. */
(function () {
  "use strict";

  var NS = "http://www.w3.org/2000/svg";
  var graph = window.TVA_GRAPH;
  var arc = window.TVA_ARC || {};
  var rail = document.getElementById("desk-rail");
  var caseEl = document.getElementById("desk-case");
  var chipsEl = document.getElementById("desk-filters");
  var zoomEl = document.getElementById("desk-zoom");
  if (!rail || !caseEl || !graph || !graph.lanes) return;

  var WORLD = window.WORLD_ID || (document.body.getAttribute("data-world") || "");
  var scenesById = arc.scenes || {};
  var lanesById = arc.lanes || {};
  var sceneMeta = {};
  var laneById = {};
  var nodeIndex = {};
  var clusterOf = {};
  var clusters = [];
  var laneIndex = {};
  var zoomChips = [];
  var filter = "";
  var selected = null;
  var zoom = 0;
  var caseArcId = null;
  var drawnOnce = false;
  var popState = null;

  var LEVELS = ["event", "day", "week", "month", "year"];
  var LEVEL_LABEL = { event: "EVENT", day: "DAY", week: "WEEK", month: "MONTH", year: "YEAR" };
  var MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];

  /* Index every event once, whatever the zoom, so selection and the status chips survive
     the rail being rebuilt when events collapse into bundles. */
  graph.lanes.forEach(function (lane) {
    laneById[lane.id] = lane;
    (lane.scenes || []).forEach(function (s) {
      sceneMeta[s.id] = { scene: s, lane: lane };
    });
  });

  /* ---------- helpers ---------- */

  function svg(tag, attrs) {
    var node = document.createElementNS(NS, tag);
    if (attrs) {
      for (var key in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, key) && attrs[key] != null) {
          node.setAttribute(key, String(attrs[key]));
        }
      }
    }
    return node;
  }

  function svgText(tag, attrs, value) {
    var node = svg(tag, attrs);
    node.textContent = value == null ? "" : String(value);
    return node;
  }

  function el(tag, cls, value) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value != null) node.textContent = String(value);
    return node;
  }

  function pad(n) {
    var s = String(n);
    while (s.length < 4) s = "0" + s;
    return s;
  }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  function statusClass(state) {
    if (state === "filed") return " is-filed";
    if (state === "pending") return " is-pending";
    if (state === "pruned") return " is-pruned";
    return "";
  }

  /* ---------- dates ----------
     The server sends each scene's parsed date as [year, month, day] with the unknown
     pieces null (`fields.date_parts`). Free text never reaches the client raw for
     geometry — only for the tooltip and the detail sheet. */

  function partsOf(s) {
    var d = s && s.date;
    if (!d) {
      var info = scenesById[s && s.id] || {};
      d = info.date;
    }
    if (!d || !d.length) return null;
    var y = Number(d[0]) || 0;
    var m = Number(d[1]) || 0;
    var day = Number(d[2]) || 0;
    if (!y) return null;
    return { y: y, m: m, d: day };
  }

  function isoOf(p) {
    var out = String(p.y);
    if (p.m) out += "-" + pad2(p.m);
    if (p.m && p.d) out += "-" + pad2(p.d);
    return out;
  }

  /* Compact in-universe date for under a hexagon: DEC 18 2026, DEC 2026, 2026. */
  function shortDate(s) {
    var p = partsOf(s);
    if (!p) return "TIME ?";
    if (p.m && p.d) return MON[p.m - 1] + " " + p.d + " " + p.y;
    if (p.m) return MON[p.m - 1] + " " + p.y;
    return String(p.y);
  }

  function utcDate(y, m, d) {
    var dt = new Date(Date.UTC(2000, 0, 1));
    dt.setUTCFullYear(y, (m || 1) - 1, d || 1);
    return dt;
  }

  /* The Monday-to-Sunday week a full date falls in, with a range label for the bundle. */
  function weekOf(p) {
    var start = utcDate(p.y, p.m, p.d);
    var shift = (start.getUTCDay() + 6) % 7;
    start = new Date(start.getTime() - shift * 86400000);
    var end = new Date(start.getTime() + 6 * 86400000);
    var sy = start.getUTCFullYear(), sm = start.getUTCMonth() + 1, sd = start.getUTCDate();
    var ey = end.getUTCFullYear(), em = end.getUTCMonth() + 1, ed = end.getUTCDate();
    var label;
    if (sy === ey && sm === em) {
      label = MON[sm - 1] + " " + sd + "\u2013" + ed + " " + sy;
    } else if (sy === ey) {
      label = MON[sm - 1] + " " + sd + "\u2013" + MON[em - 1] + " " + ed + " " + sy;
    } else {
      label = MON[sm - 1] + " " + sd + " " + sy + "\u2013" + MON[em - 1] + " " + ed + " " + ey;
    }
    return { key: sy + "-" + pad2(sm) + "-" + pad2(sd), label: label };
  }

  /* Which bundle a scene belongs to at a given zoom, or null when it has no date at all
     (undated scenes always stay their own hexagon). Partial dates fall back to the
     coarsest piece they actually have, so a year-only scene bundles by year even at
     the day level instead of being silently dropped. */
  function bucketOf(s, level) {
    var p = partsOf(s);
    if (!p) return null;
    if (level === "week" && p.m && p.d) {
      var w = weekOf(p);
      return { key: "w" + w.key, label: w.label };
    }
    if ((level === "day" || level === "week") && p.m && p.d) {
      return { key: "d" + isoOf(p), label: shortDate(s) };
    }
    if (level !== "year" && p.m) {
      return { key: "m" + p.y + "-" + pad2(p.m), label: MON[p.m - 1] + " " + p.y };
    }
    return { key: "y" + p.y, label: String(p.y) };
  }

  function hexPoints(cx, cy, r) {
    var dx = r * 0.866, dy = r * 0.5;
    var pts = [
      [cx, cy - r], [cx + dx, cy - dy], [cx + dx, cy + dy],
      [cx, cy + r], [cx - dx, cy + dy], [cx - dx, cy - dy]
    ];
    return pts.map(function (pt) {
      return pt[0].toFixed(1) + "," + pt[1].toFixed(1);
    }).join(" ");
  }

  /* ---------- draw the rail ---------- */

  function drawSceneNode(g, lane, s) {
    var node = svg("g", {
      class: "dl-node" + (s.live ? " is-live" : "") + statusClass(s.state),
      tabindex: "0",
      role: "button",
      "aria-label": (s.title || "Event") + (s.when ? ", " + s.when : ""),
    });
    node.dataset.scene = s.id;
    node.dataset.state = s.state || "live";
    nodeIndex[s.id] = node;

    node.appendChild(svg("polygon", { points: s.hex }));
    node.appendChild(svgText("text", {
      class: "dl-idx", x: s.x, y: s.y - 14, "text-anchor": "middle",
    }, s.idx));
    node.appendChild(svgText("text", {
      class: "dl-scene", x: s.x, y: s.y + 22, "text-anchor": "middle",
    }, s.short || s.title));
    node.appendChild(svgText("text", {
      class: "dl-date", x: s.x, y: s.y + 35, "text-anchor": "middle",
    }, shortDate(s)));
    if (s.live) {
      node.appendChild(svgText("text", {
        class: "dl-live", x: s.x, y: s.y + 48, "text-anchor": "middle",
      }, "LIVE"));
    }

    var tip = svg("title");
    tip.textContent = (s.title || "Event") +
      (s.when ? " — " + s.when : "") +
      " (" + (s.turns || 0) + " msg)";
    node.appendChild(tip);

    node.addEventListener("click", function () { openScene(s.id); });
    node.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
        ev.preventDefault();
        openScene(s.id);
      }
    });
    g.appendChild(node);
  }

  function drawCluster(g, lane, grp) {
    var sum = 0;
    grp.members.forEach(function (m) { sum += m.x; });
    var cx = sum / grp.members.length;
    var cy = grp.members[0].y;
    var live = grp.members.some(function (m) { return m.live; });
    var states = grp.members.map(function (m) { return m.state || "live"; });
    var node = svg("g", {
      class: "dl-node dl-cluster" + (live ? " is-live" : ""),
      tabindex: "0",
      role: "button",
      "aria-label": grp.members.length + " events bundled, " + grp.label,
    });
    node.dataset.states = states.join(",");
    clusters.push({ el: node, states: states, members: grp.members });
    grp.members.forEach(function (m) { clusterOf[m.id] = node; });

    node.appendChild(svg("polygon", { points: hexPoints(cx, cy, 13) }));
    node.appendChild(svgText("text", {
      class: "dl-count", x: cx, y: cy + 4, "text-anchor": "middle",
    }, String(grp.members.length)));
    node.appendChild(svgText("text", {
      class: "dl-scene", x: cx, y: cy + 27, "text-anchor": "middle",
    }, grp.label));

    var tip = svg("title");
    tip.textContent = grp.members.length + " events — " + grp.label + "\n" +
      grp.members.map(function (m) { return (m.idx || "") + " " + (m.title || ""); }).join("\n");
    node.appendChild(tip);

    node.addEventListener("click", function () { openCluster(grp); });
    node.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
        ev.preventDefault();
        openCluster(grp);
      }
    });
    g.appendChild(node);
  }

  function drawLane(lane, i) {
    var g = svg("g", {
      class: "dl-lane" + (lane.pruned ? " is-pruned" : ""),
      "data-arc": lane.id,
    });
    g.style.setProperty("--lane", lane.color || "#ffb02e");
    g.style.setProperty("--d", (i * 0.14).toFixed(2) + "s");
    laneIndex[lane.id] = g;

    var hit = svg("path", { class: "dl-hit", d: lane.path });
    hit.addEventListener("click", function () { openArc(lane.id); });
    g.appendChild(hit);

    g.appendChild(svg("path", { class: "dl-line", d: lane.path }));

    var title = svgText("text", {
      class: "dl-title", x: lane.title_x, y: lane.title_y,
    }, lane.title_short || lane.title);
    title.addEventListener("click", function () { openArc(lane.id); });
    g.appendChild(title);

    if (lane.meta) {
      g.appendChild(svgText("text", {
        class: "dl-meta", x: lane.title_x, y: lane.meta_y,
      }, lane.meta));
    }

    var level = LEVELS[zoom];
    if (level === "event") {
      (lane.scenes || []).forEach(function (s) { drawSceneNode(g, lane, s); });
    } else {
      var groups = [], byKey = {};
      (lane.scenes || []).forEach(function (s) {
        var b = bucketOf(s, level);
        if (!b) { drawSceneNode(g, lane, s); return; }
        var grp = byKey[b.key];
        if (!grp) {
          grp = byKey[b.key] = { key: b.key, label: b.label, members: [] };
          groups.push(grp);
        }
        grp.members.push(s);
      });
      groups.forEach(function (grp) {
        if (grp.members.length === 1) drawSceneNode(g, lane, grp.members[0]);
        else drawCluster(g, lane, grp);
      });
    }

    (lane.world_nodes || []).forEach(function (wn) {
      var a = svg("a", {
        class: "dl-wnode",
        href: "/worlds/" + WORLD + "/entities/" + wn.id,
      });
      a.appendChild(svg("path", {
        d: "M " + wn.x + " " + (wn.y + 46) + " l 6 6 l -6 6 l -6 -6 z",
      }));
      var tip = svg("title");
      tip.textContent = (wn.label || "Entry") + (wn.kind ? " — " + wn.kind : "");
      a.appendChild(tip);
      g.appendChild(a);
    });

    return g;
  }

  function buildRail() {
    rail.replaceChildren();
    nodeIndex = {};
    clusterOf = {};
    clusters = [];
    laneIndex = {};

    var chart = svg("svg", {
      class: "desk-svg",
      viewBox: "0 0 " + graph.width + " " + graph.height,
      width: graph.width,
      height: graph.height,
      role: "img",
      "aria-label": "Timeline rail map",
    });
    graph.lanes.forEach(function (lane, i) { chart.appendChild(drawLane(lane, i)); });
    rail.appendChild(chart);

    /* Draw-in once: measure each line so the stroke can sweep on from nothing. Rebuilds
       at another zoom level repaint at full length so the rail does not flicker. */
    if (!drawnOnce) {
      drawnOnce = true;
      Array.prototype.forEach.call(chart.querySelectorAll(".dl-line"), function (line) {
        try {
          var len = Math.ceil(line.getTotalLength());
          line.style.setProperty("--len", len + "px");
          if (line.parentNode) line.parentNode.classList.add("is-drawing");
        } catch (e) { /* geometry API absent: line simply shows */ }
      });
    }
  }

  /* ---------- zoom: event -> day -> week -> month -> year ---------- */

  function buildZoom() {
    if (!zoomEl) return;
    zoomEl.replaceChildren();
    zoomChips = [];
    LEVELS.forEach(function (name, i) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "desk-chip desk-zoom-chip" + (i === zoom ? " on" : "");
      b.textContent = LEVEL_LABEL[name];
      b.setAttribute("aria-pressed", i === zoom ? "true" : "false");
      b.title = i === 0 ? "One hexagon per event" : "Bundle events by " + name;
      b.addEventListener("click", function () { setZoom(i); });
      zoomEl.appendChild(b);
      zoomChips.push(b);
    });
  }

  function setZoom(next) {
    var clamped = Math.max(0, Math.min(LEVELS.length - 1, next));
    if (clamped === zoom) return;
    zoom = clamped;
    zoomChips.forEach(function (b, i) {
      b.classList.toggle("on", i === zoom);
      b.setAttribute("aria-pressed", i === zoom ? "true" : "false");
    });
    buildRail();
    applyFilter();
    markSelected();
    /* A bundle sheet describes nodes that were just redrawn, so it closes; an event
       sheet still names the same event and stays. */
    if (popState && popState.kind === "cluster") closePop();
  }

  /* ---------- status filter chips ---------- */

  function buildChips() {
    if (!chipsEl) return;
    var counts = { live: 0, pending: 0, filed: 0, pruned: 0 };
    var total = 0;
    Object.keys(sceneMeta).forEach(function (id) {
      var st = sceneMeta[id].scene.state || "live";
      counts[st] = (counts[st] || 0) + 1;
      total += 1;
    });
    var defs = [
      ["", "ALL", total],
      ["live", "LIVE", counts.live || 0],
      ["pending", "PENDING", counts.pending || 0],
      ["filed", "FILED", counts.filed || 0],
      ["pruned", "PRUNED", counts.pruned || 0],
    ];
    defs.forEach(function (def) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "desk-chip" + (def[0] === "" ? " on" : "");
      b.dataset.state = def[0];
      b.textContent = def[1] + " · " + def[2];
      b.addEventListener("click", function () {
        filter = def[0];
        Array.prototype.forEach.call(chipsEl.children, function (c) {
          c.classList.toggle("on", c === b);
        });
        applyFilter();
      });
      chipsEl.appendChild(b);
    });
  }

  function applyFilter() {
    Object.keys(nodeIndex).forEach(function (id) {
      var n = nodeIndex[id];
      var st = n.dataset.state || "live";
      n.classList.toggle("is-dim", Boolean(filter) && filter !== st);
    });
    clusters.forEach(function (c) {
      var keep = !filter || c.states.indexOf(filter) >= 0;
      c.el.classList.toggle("is-dim", !keep);
    });
  }

  /* ---------- selection ---------- */

  function clearMarks() {
    Object.keys(nodeIndex).forEach(function (id) { nodeIndex[id].classList.remove("is-selected"); });
    clusters.forEach(function (c) { c.el.classList.remove("is-selected"); });
    Object.keys(laneIndex).forEach(function (id) { laneIndex[id].classList.remove("is-active"); });
  }

  function reveal(node) {
    if (!node || !rail) return;
    var box = node.getBoundingClientRect();
    var rbox = rail.getBoundingClientRect();
    if (box.left < rbox.left + 24 || box.right > rbox.right - 24) {
      rail.scrollLeft += box.left - rbox.left - rbox.width / 2;
    }
  }

  function markSelected() {
    clearMarks();
    if (!selected) return;
    if (selected.kind === "scene") {
      /* At a bundled zoom the scene itself is not drawn — light its bundle instead. */
      var node = nodeIndex[selected.id] || clusterOf[selected.id];
      if (node) {
        node.classList.add("is-selected");
        var laneG = node.closest ? node.closest(".dl-lane") : null;
        if (laneG) laneG.classList.add("is-active");
        reveal(node);
      }
    } else {
      var lg = laneIndex[selected.id];
      if (lg) lg.classList.add("is-active");
    }
  }

  function eventOrder() {
    var out = [];
    graph.lanes.forEach(function (lane) {
      (lane.scenes || []).forEach(function (s) { out.push(s.id); });
    });
    return out;
  }

  function step(dir) {
    var ids = eventOrder();
    if (!ids.length) return;
    var at = selected && selected.kind === "scene" ? ids.indexOf(selected.id) : -1;
    if (at < 0) at = 0;
    else at = Math.max(0, Math.min(ids.length - 1, at + dir));
    openScene(ids[at]);
  }

  function openScene(id) {
    var meta = sceneMeta[id];
    if (!meta) return;
    selected = { kind: "scene", id: id };
    markSelected();
    if (caseArcId !== meta.lane.id) renderArc(meta.lane.id);
    popState = { kind: "scene", id: id };
    showPop(scenePop(id));
  }

  function openCluster(grp) {
    popState = { kind: "cluster", key: grp.key };
    showPop(clusterPop(grp));
  }

  function openArc(id) {
    selected = { kind: "arc", id: id };
    markSelected();
    closePop();
    renderArc(id);
  }

  /* ---------- case file (one line of the rail) ---------- */

  function rowsInto(dl) {
    return function (label, value) {
      if (value == null || value === "") return;
      dl.appendChild(el("dt", "", label));
      dl.appendChild(el("dd", "", value));
    };
  }

  function renderArc(id) {
    var lane = laneById[id];
    if (!lane) return;
    var info = lanesById[id] || {};
    caseArcId = id;

    caseEl.replaceChildren();
    var kick = "ARC " + pad(id) +
      (info.parent || lane.parent_id ? " // FORK OF " + pad(info.parent || lane.parent_id) : " // ROOT LINE");
    caseEl.appendChild(el("p", "desk-kicker", kick));
    caseEl.appendChild(el("h2", "", lane.title));
    caseEl.appendChild(el("p", "desk-meta", lane.meta || ""));

    var dl = document.createElement("dl");
    dl.className = "desk-rows";
    var row = rowsInto(dl);
    row("STATUS", lane.pruned ? "PRUNED" : "ON RECORD");
    row("EVENTS", String((lane.scenes || []).length));
    if (lane.parent_id) {
      var parent = laneById[lane.parent_id];
      row("PARENT", parent ? parent.title : ("Arc " + pad(lane.parent_id)));
    } else {
      row("PARENT", "Root timeline");
    }
    row("ENTRIES", String(lane.entry_count || 0));
    if (lane.dev_count) row("DEV ORDERS", String(lane.dev_count));
    row("WORLD LAYER", lane.world_overlay ? "shown on rail" : "hidden");
    caseEl.appendChild(dl);

    caseEl.appendChild(el("p", "desk-hint",
      "Every event on this line is a date-stamped hexagon on the rail. Pick one for its detail sheet."));

    var acts = el("div", "desk-actions");
    var openArcLink = el("a", "button", "Open arc terminal →");
    openArcLink.href = info.url || ("/worlds/" + WORLD + "/timelines/" + id);
    acts.appendChild(openArcLink);
    var tree = el("a", "button ghost", "Family tree");
    tree.href = "/worlds/" + WORLD + "/timelines/" + id + "/relations";
    acts.appendChild(tree);
    caseEl.appendChild(acts);
  }

  /* ---------- event detail sheet (pop-up) ---------- */

  var popEl = null, popKick = null, popBody = null, popCard = null, lastFocus = null;

  function ensurePop() {
    if (popEl) return;
    popEl = el("div", "desk-pop");
    popEl.hidden = true;

    var back = el("div", "desk-pop-backdrop");
    back.addEventListener("click", closePop);
    popEl.appendChild(back);

    popCard = el("div", "desk-pop-card");
    popCard.setAttribute("role", "dialog");
    popCard.setAttribute("aria-modal", "true");
    popCard.setAttribute("tabindex", "-1");

    var top = el("div", "desk-pop-top");
    popKick = el("p", "desk-kicker", "");
    top.appendChild(popKick);

    var nav = el("div", "desk-pop-nav");
    var prev = el("button", "desk-pop-btn", "\u25c0");
    prev.type = "button";
    prev.setAttribute("aria-label", "Previous event");
    prev.title = "Previous event (←)";
    prev.addEventListener("click", function () { step(-1); });
    nav.appendChild(prev);
    var next = el("button", "desk-pop-btn", "\u25b6");
    next.type = "button";
    next.setAttribute("aria-label", "Next event");
    next.title = "Next event (→)";
    next.addEventListener("click", function () { step(1); });
    nav.appendChild(next);
    var close = el("button", "desk-pop-btn desk-pop-x", "\u2715");
    close.type = "button";
    close.setAttribute("aria-label", "Close detail sheet");
    close.title = "Close (Esc)";
    close.addEventListener("click", closePop);
    nav.appendChild(close);
    top.appendChild(nav);

    popCard.appendChild(top);
    popBody = el("div", "desk-pop-body");
    popCard.appendChild(popBody);
    popEl.appendChild(popCard);
    document.body.appendChild(popEl);
  }

  function showPop(data) {
    ensurePop();
    popKick.textContent = data.kicker || "";
    popBody.replaceChildren();
    (data.body || []).forEach(function (n) { popBody.appendChild(n); });
    if (popEl.hidden) lastFocus = document.activeElement;
    popEl.hidden = false;
    document.body.classList.add("desk-pop-open");
    popCard.scrollTop = 0;
    popCard.focus();
  }

  function closePop() {
    if (!popEl || popEl.hidden) return;
    popEl.hidden = true;
    popState = null;
    document.body.classList.remove("desk-pop-open");
    if (lastFocus && lastFocus.focus) {
      try { lastFocus.focus(); } catch (e) { /* focus target gone: leave focus where it is */ }
    }
    lastFocus = null;
  }

  function scenePop(id) {
    var meta = sceneMeta[id];
    var info = scenesById[id] || {};
    var s = meta.scene;
    var lane = meta.lane;
    var body = [];

    body.push(el("h2", "desk-pop-title", s.title || info.title || "Untitled scene"));

    var bits = [];
    var when = info.when || s.when || "";
    if (when) bits.push(when);
    if (info.location) bits.push(info.location);
    body.push(el("p", "desk-meta", bits.join(" · ") || "No timeframe on file"));

    var dl = document.createElement("dl");
    dl.className = "desk-rows";
    var row = rowsInto(dl);
    row("DATE", shortDate(s));
    row("STATUS", info.label || (s.state || "live").toUpperCase());
    row("ARC", lane.title + " // " + pad(lane.id));
    if (info.mode) row("MODE", info.mode + (info.player ? " · " + info.player : ""));
    var turns = s.turns || info.turns || 0;
    row("TURNS", turns + " message" + (turns === 1 ? "" : "s"));
    if (info.desc) row("BRIEF", info.desc);
    body.push(dl);

    var acts = el("div", "desk-actions");
    if (info.url) {
      var open = el("a", "button", "Open scene →");
      open.href = info.url;
      acts.appendChild(open);
    }
    var arcLink = el("a", "button ghost", "Arc terminal");
    arcLink.href = "/worlds/" + WORLD + "/timelines/" + lane.id;
    acts.appendChild(arcLink);
    var arcFile = el("button", "ghost", "Arc case file");
    arcFile.type = "button";
    arcFile.addEventListener("click", function () { closePop(); openArc(lane.id); });
    acts.appendChild(arcFile);
    body.push(acts);

    return {
      kicker: "EVENT " + (s.idx || info.number || "") + " // ARC " + pad(lane.id),
      body: body,
    };
  }

  function clusterPop(grp) {
    var body = [];
    body.push(el("h2", "desk-pop-title", grp.label));
    body.push(el("p", "desk-meta",
      grp.members.length + " events fall in this " + LEVELS[zoom] + " bundle"));

    var list = document.createElement("ol");
    list.className = "desk-scenes";
    grp.members.forEach(function (m) {
      var li = document.createElement("li");
      var b = document.createElement("button");
      b.type = "button";
      b.appendChild(el("span", "sc-idx", m.idx || ""));
      b.appendChild(el("span", "sc-name", m.title || "Untitled"));
      b.appendChild(el("span", "sc-date", shortDate(m)));
      if (m.live) b.appendChild(el("span", "sc-live", "LIVE"));
      b.addEventListener("click", function () { openScene(m.id); });
      li.appendChild(b);
      list.appendChild(li);
    });
    body.push(list);

    return { kicker: "BUNDLE // " + LEVEL_LABEL[LEVELS[zoom]], body: body };
  }

  /* ---------- boot ---------- */

  buildZoom();
  buildChips();
  buildRail();

  var liveEvent = null, firstEvent = null;
  graph.lanes.forEach(function (lane) {
    (lane.scenes || []).forEach(function (s) {
      if (!firstEvent) firstEvent = s;
      if (s.live && !liveEvent) liveEvent = s;
    });
  });
  var pick = liveEvent || firstEvent;
  if (pick && sceneMeta[pick.id]) {
    selected = { kind: "scene", id: pick.id };
    markSelected();
    renderArc(sceneMeta[pick.id].lane.id);
  } else if (graph.lanes.length) {
    selected = { kind: "arc", id: graph.lanes[0].id };
    markSelected();
    renderArc(graph.lanes[0].id);
  }

  /* Arrow keys step between events in rail order; +/- (or Ctrl + wheel) changes the
     bundling level so the timeline can be pulled back to a month or a year at a glance. */
  rail.addEventListener("keydown", function (ev) {
    if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
      ev.preventDefault();
      step(ev.key === "ArrowRight" ? 1 : -1);
      return;
    }
    if (ev.key === "-" || ev.key === "_") {
      ev.preventDefault();
      setZoom(zoom + 1);
      return;
    }
    if (ev.key === "+" || ev.key === "=") {
      ev.preventDefault();
      setZoom(zoom - 1);
    }
  });

  rail.addEventListener("wheel", function (ev) {
    if (!ev.ctrlKey && !ev.metaKey) return;
    ev.preventDefault();
    setZoom(zoom + (ev.deltaY > 0 ? 1 : -1));
  }, { passive: false });

  document.addEventListener("keydown", function (ev) {
    if (!popEl || popEl.hidden) return;
    if (ev.key === "Escape") { ev.preventDefault(); closePop(); return; }
    if (ev.key === "ArrowLeft") { ev.preventDefault(); step(-1); return; }
    if (ev.key === "ArrowRight") { ev.preventDefault(); step(1); return; }
    if (ev.key === "Tab") {
      var focusables = popCard.querySelectorAll(
        "button, a[href], [tabindex]:not([tabindex='-1'])"
      );
      if (!focusables.length) return;
      var first = focusables[0];
      var last = focusables[focusables.length - 1];
      if (ev.shiftKey && document.activeElement === first) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    }
  });
})();
