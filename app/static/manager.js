/* The entry manager: live filters, sorting, row selection and bulk controls.

   The whole table is already in the document, so filtering and sorting are a DOM pass rather
   than a request. Every row carries its kind, importance, trigger, timeline, health flags and
   a lowercased search haystack, which is what the filters test against. Ticking rows feeds the
   bulk form (the checkboxes carry form="bulk-form"), and the selection count keeps the Apply
   button honest. */
(function () {
  "use strict";

  var root = document.querySelector("[data-manager]");
  if (!root) return;

  var body = root.querySelector("#mgr-body");
  var rows = Array.prototype.slice.call(body.querySelectorAll(".mgr-row"));
  var q = root.querySelector("#mgr-q");
  var kindSel = root.querySelector("#mgr-kind");
  var impSel = root.querySelector("#mgr-importance");
  var trigSel = root.querySelector("#mgr-trigger");
  var timelineSel = root.querySelector("#mgr-timeline");
  var missingSel = root.querySelector("#mgr-missing");
  var sortSel = root.querySelector("#mgr-sort");
  var clearBtn = root.querySelector("#mgr-clear");
  var foundEl = root.querySelector("#mgr-found");
  var noneEl = root.querySelector("#mgr-none");
  var allBox = root.querySelector("#mgr-all");
  var countEl = root.querySelector("#mgr-sel-count");
  var applyBtn = root.querySelector("#mgr-apply");
  var actionSel = root.querySelector("#mgr-action");
  var impVal = root.querySelector("#mgr-importance-value");
  var trigVal = root.querySelector("#mgr-trigger-value");
  var kwVal = root.querySelector("#mgr-keywords-value");
  var total = rows.length;

  function checkboxes() {
    return Array.prototype.slice.call(body.querySelectorAll(".mgr-check"));
  }

  function selected() {
    return checkboxes().filter(function (c) { return c.checked; });
  }

  function applyFilters() {
    var text = (q.value || "").trim().toLowerCase();
    var kind = kindSel.value;
    var imp = impSel.value;
    var trig = trigSel.value;
    var tim = timelineSel.value;
    var miss = missingSel.value;
    var shown = 0;
    rows.forEach(function (row) {
      var ok = true;
      if (text && (row.dataset.search || "").indexOf(text) === -1) ok = false;
      if (ok && kind && row.dataset.kind !== kind) ok = false;
      if (ok && imp && row.dataset.importance !== imp) ok = false;
      if (ok && trig && row.dataset.trigger !== trig) ok = false;
      if (ok && tim !== "" && row.dataset.timeline !== tim) ok = false;
      if (ok && miss) {
        if (miss === "empty") ok = row.dataset.empty === "1";
        else if (miss === "anyfield") ok = row.dataset.anyfield === "1";
        else if (miss === "noavatar") ok = row.dataset.noavatar === "1";
        else if (miss === "nokeywords") ok = row.dataset.nokeywords === "1";
      }
      row.hidden = !ok;
      if (ok) shown += 1;
    });
    var narrowing = Boolean(text || kind || imp || trig || tim !== "" || miss);
    if (foundEl) foundEl.textContent = narrowing ? shown + " of " + total : "";
    if (noneEl) noneEl.hidden = !(narrowing && shown === 0);
    if (clearBtn) clearBtn.hidden = !narrowing;
  }

  function sortRows() {
    var mode = sortSel.value;
    var sorted = rows.slice();
    sorted.sort(function (a, b) {
      if (mode === "kind") {
        var k = (a.dataset.kind || "").localeCompare(b.dataset.kind || "");
        if (k) return k;
        return (a.dataset.name || "").localeCompare(b.dataset.name || "");
      }
      if (mode === "importance") {
        var r = Number(a.dataset.rank) - Number(b.dataset.rank);
        if (r) return r;
        return (a.dataset.name || "").localeCompare(b.dataset.name || "");
      }
      if (mode === "filled") {
        var f = Number(a.dataset.filled) - Number(b.dataset.filled);
        if (f) return f;
        return (a.dataset.name || "").localeCompare(b.dataset.name || "");
      }
      if (mode === "id") {
        return Number(b.dataset.id) - Number(a.dataset.id);
      }
      return (a.dataset.name || "").localeCompare(b.dataset.name || "");
    });
    sorted.forEach(function (row) { body.appendChild(row); });
  }

  function syncSelection() {
    var picked = selected();
    if (countEl) countEl.textContent = String(picked.length);
    if (applyBtn) applyBtn.disabled = picked.length === 0;
    if (allBox) {
      var visible = rows.filter(function (r) { return !r.hidden; });
      var visibleChecked = visible.filter(function (r) { return r.querySelector(".mgr-check").checked; });
      allBox.checked = visible.length > 0 && visibleChecked.length === visible.length;
      allBox.indeterminate = visibleChecked.length > 0 && visibleChecked.length < visible.length;
    }
  }

  function syncActionControls() {
    var action = actionSel.value;
    if (impVal) impVal.hidden = action !== "importance";
    if (trigVal) trigVal.hidden = action !== "trigger";
    if (kwVal) kwVal.hidden = action !== "add_keywords";
  }

  [q, kindSel, impSel, trigSel, timelineSel, missingSel].forEach(function (el) {
    if (!el) return;
    el.addEventListener("input", applyFilters);
    el.addEventListener("change", applyFilters);
  });
  if (sortSel) sortSel.addEventListener("change", function () { sortRows(); applyFilters(); });

  if (clearBtn) {
    clearBtn.addEventListener("click", function () {
      q.value = "";
      kindSel.value = "";
      impSel.value = "";
      trigSel.value = "";
      timelineSel.value = "";
      missingSel.value = "";
      applyFilters();
    });
  }

  body.addEventListener("change", function (e) {
    if (e.target && e.target.classList.contains("mgr-check")) syncSelection();
  });

  if (allBox) {
    allBox.addEventListener("change", function () {
      var on = allBox.checked;
      rows.forEach(function (row) {
        if (row.hidden) return;
        row.querySelector(".mgr-check").checked = on;
      });
      syncSelection();
    });
  }

  if (actionSel) {
    actionSel.addEventListener("change", syncActionControls);
  }

  var bulkForm = root.querySelector("#bulk-form");
  if (bulkForm) {
    bulkForm.addEventListener("submit", function (e) {
      if (actionSel && actionSel.value === "delete") {
        var n = selected().length;
        if (!window.confirm("Delete " + n + " entr" + (n === 1 ? "y" : "ies") + "? This cannot be undone.")) {
          e.preventDefault();
        }
      }
    });
  }

  sortRows();
  applyFilters();
  syncActionControls();
  syncSelection();
})();
