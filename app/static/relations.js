(function () {
  const canvas = document.getElementById("tree-canvas");
  if (!canvas) return;

  const svg = document.getElementById("tree-svg");
  const wrap = document.getElementById("tree-canvas-wrap");

  const ENTITIES = JSON.parse(canvas.dataset.entities);
  const RELATIONS = JSON.parse(canvas.dataset.relations);
  const POSITIONS = JSON.parse(canvas.dataset.positions);
  const KINDS = JSON.parse(canvas.dataset.kinds);
  const SAVE_URL = canvas.dataset.saveUrl;
  const CREATE_URL = canvas.dataset.createUrl;
  const DELETE_BASE = canvas.dataset.deleteBase;

  const NODE_W = 150;
  const NODE_H = 64;
  const GAP_X = 180;
  const GAP_Y = 130;
  const PAD = 60;
  const COLS = 2;

  let nodes = [];
  let dragging = null;
  let connecting = null;
  let tempLine = null;
  let saveTimer = 0;
  let pendingSaves = {};
  let viewScale = 1;

  function escapeHtml(text) {
    const d = document.createElement("div");
    d.textContent = text == null ? "" : String(text);
    return d.innerHTML;
  }

  function kindLabel(key) {
    for (const [k, label] of KINDS) {
      if (k === key) return label;
    }
    return key;
  }

  function autoPosition(idx) {
    return {
      x: PAD + (idx % COLS) * GAP_X,
      y: PAD + Math.floor(idx / COLS) * GAP_Y,
    };
  }

  function init() {
    nodes = ENTITIES.map((e, i) => {
      const pos = POSITIONS[String(e.id)] || POSITIONS[e.id] || autoPosition(i);
      return { ...e, x: pos.x, y: pos.y, el: null };
    });
    for (const node of nodes) node.el = createNodeElement(node);
    updateCanvasSize();
    drawConnections();
    setupDrag();
    setupConnect();
    setupToolbar();
    setupModal();
    fitView();
  }

  function createNodeElement(node) {
    const el = document.createElement("div");
    el.className = "tree-node-card";
    el.dataset.id = node.id;
    el.style.left = node.x + "px";
    el.style.top = node.y + "px";
    if (node.color) el.style.setProperty("--who", node.color);
    el.innerHTML =
      '<div class="node-connect-handle" data-action="connect" title="Drag onto another card to connect">⊕</div>' +
      '<div class="node-body">' +
      '<div class="node-name">' + escapeHtml(node.name) + '</div>' +
      '<div class="node-kind">' + escapeHtml(node.kind) + '</div>'      +
      '</div>';
    canvas.appendChild(el);
    return el;
  }

  function updateCanvasSize() {
    let maxX = PAD, maxY = PAD;
    for (const node of nodes) {
      maxX = Math.max(maxX, node.x + NODE_W);
      maxY = Math.max(maxY, node.y + NODE_H);
    }
    const w = maxX + PAD;
    const h = maxY + PAD;
    canvas.style.width = w + "px";
    canvas.style.height = h + "px";
    svg.setAttribute("width", w);
    svg.setAttribute("height", h);
  }

  function drawConnections() {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    for (const r of RELATIONS) {
      const from = nodes.find(n => n.id === r.parent_id);
      const to = nodes.find(n => n.id === r.child_id);
      if (!from || !to) continue;
      drawConnection(from, to, r);
    }
  }

  function drawConnection(from, to, relation) {
    const x1 = from.x + NODE_W / 2;
    const y1 = from.y + NODE_H;
    const x2 = to.x + NODE_W / 2;
    const y2 = to.y;
    const midY = (y1 + y2) / 2;
    const ns = "http://www.w3.org/2000/svg";

    const hit = document.createElementNS(ns, "path");
    hit.setAttribute("d", "M " + x1 + " " + y1 + " C " + x1 + " " + midY + ", " + x2 + " " + midY + ", " + x2 + " " + y2);
    hit.setAttribute("class", "tree-connection-hit");
    hit.dataset.relationId = relation.id;
    hit.addEventListener("click", function (e) {
      e.stopPropagation();
      deleteRelation(relation);
    });
    svg.appendChild(hit);

    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M " + x1 + " " + y1 + " C " + x1 + " " + midY + ", " + x2 + " " + midY + ", " + x2 + " " + y2);
    path.setAttribute("class", "tree-connection");
    svg.appendChild(path);

    const arrow = document.createElementNS(ns, "polygon");
    arrow.setAttribute("points", x2 + "," + y2 + " " + (x2 - 6) + "," + (y2 - 10) + " " + (x2 + 6) + "," + (y2 - 10));
    arrow.setAttribute("class", "tree-arrow");
    svg.appendChild(arrow);

    const label = document.createElementNS(ns, "text");
    label.setAttribute("x", (x1 + x2) / 2);
    label.setAttribute("y", midY - 4);
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("class", "tree-label");
    label.textContent = kindLabel(relation.kind);
    svg.appendChild(label);
  }

  function setupDrag() {
    canvas.addEventListener("pointerdown", function (e) {
      if (e.target.closest("[data-action='connect']")) return;
      const card = e.target.closest(".tree-node-card");
      if (!card) return;
      const id = parseInt(card.dataset.id);
      const node = nodes.find(n => n.id === id);
      if (!node) return;
      dragging = { node: node, startX: e.clientX, startY: e.clientY, origX: node.x, origY: node.y };
      card.setPointerCapture(e.pointerId);
      card.classList.add("dragging");
    });

    canvas.addEventListener("pointermove", function (e) {
      if (!dragging) return;
      const dx = (e.clientX - dragging.startX) / viewScale;
      const dy = (e.clientY - dragging.startY) / viewScale;
      dragging.node.x = dragging.origX + dx;
      dragging.node.y = dragging.origY + dy;
      dragging.node.el.style.left = dragging.node.x + "px";
      dragging.node.el.style.top = dragging.node.y + "px";
      drawConnections();
    });

    canvas.addEventListener("pointerup", function () {
      if (!dragging) return;
      dragging.node.el.classList.remove("dragging");
      scheduleSave(dragging.node);
      updateCanvasSize();
      dragging = null;
    });
  }

  function setupConnect() {
    canvas.addEventListener("pointerdown", function (e) {
      const handle = e.target.closest("[data-action='connect']");
      if (!handle) return;
      const card = handle.closest(".tree-node-card");
      const id = parseInt(card.dataset.id);
      const node = nodes.find(n => n.id === id);
      if (!node) return;
      connecting = { fromNode: node };
      const ns = "http://www.w3.org/2000/svg";
      tempLine = document.createElementNS(ns, "line");
      tempLine.setAttribute("class", "tree-temp-line");
      tempLine.setAttribute("x1", node.x + NODE_W / 2);
      tempLine.setAttribute("y1", node.y + NODE_H / 2);
      svg.appendChild(tempLine);
      e.stopPropagation();
      e.preventDefault();
    });

    canvas.addEventListener("pointermove", function (e) {
      if (!connecting) return;
      const rect = canvas.getBoundingClientRect();
      tempLine.setAttribute("x2", (e.clientX - rect.left) / viewScale);
      tempLine.setAttribute("y2", (e.clientY - rect.top) / viewScale);
    });

    canvas.addEventListener("pointerup", function (e) {
      if (!connecting) return;
      const card = e.target.closest(".tree-node-card");
      if (card && card !== connecting.fromNode.el) {
        const toId = parseInt(card.dataset.id);
        showConnectModal(connecting.fromNode.id, toId);
      }
      if (tempLine) tempLine.remove();
      tempLine = null;
      connecting = null;
    });
  }

  function showConnectModal(fromId, toId) {
    const modal = document.getElementById("connect-modal");
    const fromNode = nodes.find(n => n.id === fromId);
    const toNode = nodes.find(n => n.id === toId);
    document.getElementById("connect-from-name").textContent = fromNode.name;
    document.getElementById("connect-to-name").textContent = toNode.name;
    modal.dataset.fromId = fromId;
    modal.dataset.toId = toId;
    modal.hidden = false;
    document.getElementById("connect-notes").value = "";
  }

  function setupModal() {
    const modal = document.getElementById("connect-modal");
    document.getElementById("connect-confirm").addEventListener("click", function () {
      const fromId = parseInt(modal.dataset.fromId);
      const toId = parseInt(modal.dataset.toId);
      const kind = document.getElementById("connect-kind").value;
      const notes = document.getElementById("connect-notes").value;
      fetch(CREATE_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ parent_id: fromId, child_id: toId, kind: kind, notes: notes }),
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data.ok) {
            const fromNode = nodes.find(n => n.id === fromId);
            const toNode = nodes.find(n => n.id === toId);
            RELATIONS.push({
              id: data.id,
              parent_id: fromId,
              child_id: toId,
              kind: kind,
              kind_label: kindLabel(kind),
              parent_name: fromNode.name,
              child_name: toNode.name,
              notes: notes,
              timeline_id: null,
            });
            drawConnections();
            updateRelationList();
          }
          modal.hidden = true;
        })
        .catch(function (err) {
          console.error("create relation failed", err);
          modal.hidden = true;
        });
    });
    document.getElementById("connect-cancel").addEventListener("click", function () {
      modal.hidden = true;
    });
  }

  function deleteRelation(relation) {
    if (!confirm("Delete: " + relation.parent_name + " → " + relation.child_name + "?")) return;
    fetch(DELETE_BASE + "/" + relation.id + "/delete/api", { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.ok) {
          const idx = RELATIONS.findIndex(function (r) { return r.id === relation.id; });
          if (idx >= 0) RELATIONS.splice(idx, 1);
          drawConnections();
          updateRelationList();
        }
      })
      .catch(function (err) { console.error("delete relation failed", err); });
  }

  function scheduleSave(node) {
    pendingSaves[node.id] = { x: node.x, y: node.y };
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(flushSaves, 500);
  }

  function flushSaves() {
    if (!Object.keys(pendingSaves).length) return;
    const positions = Object.keys(pendingSaves).map(function (id) {
      return { entity_id: parseInt(id), x: pendingSaves[id].x, y: pendingSaves[id].y };
    });
    fetch(SAVE_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ positions: positions }),
    }).catch(function (err) { console.error("save positions failed", err); });
    pendingSaves = {};
  }

  function setupToolbar() {
    document.getElementById("tree-arrange").addEventListener("click", autoArrange);
    document.getElementById("tree-fit").addEventListener("click", fitView);
  }

  function autoArrange() {
    const childrenMap = {};
    const allChildren = new Set();
    for (const r of RELATIONS) {
      if (!childrenMap[r.parent_id]) childrenMap[r.parent_id] = [];
      childrenMap[r.parent_id].push(r.child_id);
      allChildren.add(r.child_id);
    }
    const levels = {};
    const queue = nodes.filter(function (n) { return !allChildren.has(n.id); }).map(function (n) {
      return { id: n.id, level: 0 };
    });
    while (queue.length) {
      const item = queue.shift();
      if (levels[item.id] !== undefined && levels[item.id] >= item.level) continue;
      levels[item.id] = item.level;
      for (const childId of (childrenMap[item.id] || [])) {
        queue.push({ id: childId, level: item.level + 1 });
      }
    }
    for (const node of nodes) {
      if (levels[node.id] === undefined) levels[node.id] = 0;
    }
    const levelGroups = {};
    for (const node of nodes) {
      const level = levels[node.id];
      if (!levelGroups[level]) levelGroups[level] = [];
      levelGroups[level].push(node);
    }
    for (const level of Object.keys(levelGroups)) {
      const y = PAD + parseInt(level) * GAP_Y;
      const group = levelGroups[level];
      const totalW = (group.length - 1) * GAP_X;
      const startX = PAD + Math.max(0, (wrap.clientWidth - totalW - NODE_W) / (2 * viewScale));
      group.forEach(function (node, i) {
        node.x = startX + i * GAP_X;
        node.y = y;
        node.el.style.left = node.x + "px";
        node.el.style.top = node.y + "px";
        scheduleSave(node);
      });
    }
    updateCanvasSize();
    drawConnections();
    fitView();
  }

  function fitView() {
    if (!nodes.length) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const node of nodes) {
      minX = Math.min(minX, node.x);
      minY = Math.min(minY, node.y);
      maxX = Math.max(maxX, node.x + NODE_W);
      maxY = Math.max(maxY, node.y + NODE_H);
    }
    updateCanvasSize();
    const contentW = maxX - minX + PAD * 2;
    const contentH = maxY - minY + PAD * 2;
    const availW = wrap.clientWidth - 4;
    const availH = wrap.clientHeight - 4;
    const scaleW = contentW > availW ? availW / contentW : 1;
    const scaleH = contentH > availH ? availH / contentH : 1;
    let scale = Math.min(scaleW, scaleH);
    if (scale > 1) scale = 1;
    viewScale = scale;
    canvas.style.zoom = scale;
    wrap.scrollLeft = Math.max(0, (minX - PAD / 2) * scale);
    wrap.scrollTop = Math.max(0, (minY - PAD / 2) * scale);
  }

  function updateRelationList() {
    const list = document.getElementById("relation-list");
    if (!list) return;
    list.innerHTML = "";
    for (const r of RELATIONS) {
      const li = document.createElement("li");
      li.innerHTML =
        '<strong>' + escapeHtml(r.parent_name) + '</strong>' +
        ' <span class="relation-arrow">→</span> ' +
        '<strong>' + escapeHtml(r.child_name) + '</strong>' +
        ' <span class="relation-kind-tag">' + escapeHtml(kindLabel(r.kind)) + '</span>' +
        ' <span class="relation-scope">' + (r.timeline_id ? 'timeline' : 'world') + '</span>' +
        (r.notes ? ' <span class="relation-notes">' + escapeHtml(r.notes) + '</span>' : '');
      const form = document.createElement("form");
      form.method = "post";
      form.action = DELETE_BASE + "/" + r.id + "/delete";
      form.onsubmit = function () { return confirm("Delete this relationship?"); };
      const btn = document.createElement("button");
      btn.className = "link";
      btn.textContent = "delete";
      form.append(btn);
      li.append(form);
      list.append(li);
    }
    const count = document.getElementById("relation-count");
    if (count) count.textContent = RELATIONS.length;
  }

  init();
})();
