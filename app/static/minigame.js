/* Wait arcade — a small canvas arcade for any "Generating…" screen.

   Three games rotate at random: Breakout (with falling power-ups), Pong, and a Galaga-style
   shooter. A panel floats in the middle of the screen while a job is running and disappears
   once the wait ends. Breakout keeps its exact state — bricks, ball, score, lives, power-up
   timers — in localStorage whenever the panel closes, so the next wait (or the next browser
   session) picks the run back up where it stopped.

   Everything is drawn on a fixed 300×180 logical canvas scaled to the panel; nothing is
   loaded from disk; the loop does not step while the tab is hidden. Any element carrying
   `data-wait-game` is also mounted inline. */
(function () {
  "use strict";

  var W = 300;
  var H = 180;
  var GAMES = ["breakout", "pong", "galaga"];
  var TITLES = { breakout: "Breakout", pong: "Pong", galaga: "Star sweep" };
  var HINTS = {
    breakout: "← → or drag — ↻ to restart",
    pong: "↑ ↓ or drag — first to 5",
    galaga: "← → move — auto-fire · ↻ to restart"
  };
  var LAST_KEY = "dreamloom-waitgame-last";
  var BREAKOUT_KEY = "dreamloom-breakout-state";
  var BREAKOUT_BEST_KEY = "dreamloom-breakout-best";

  var dismissed = false;
  var hadWait = false;
  var current = null;

  function sget(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function sset(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }

  /* Hiding the quiz/game panel with its X snoozes the whole popup for ten minutes: the wait
     arcade should not reappear on every single message when the reader is not in the mood for
     it. The game button still opens it on demand, and once the ten minutes are up the next
     wait brings it back by itself. localStorage so it survives a reload. */
  var SNOOZE_KEY = "dreamloom-waitgame-snoozed-until";
  var SNOOZE_MS = 10 * 60 * 1000;
  function snoozedUntil() {
    var raw = Number(sget(SNOOZE_KEY) || 0);
    return raw > Date.now() ? raw : 0;
  }
  function snooze() {
    sset(SNOOZE_KEY, String(Date.now() + SNOOZE_MS));
  }
  function rand(a, b) { return a + Math.random() * (b - a); }
  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(x, y, w, h, r);
    else ctx.rect(x, y, w, h);
    ctx.fill();
  }

  /* A fixed-position element reports offsetParent === null in every browser, so the old
     gate (`offsetParent !== null`) never let the loop step on the floating panel. Measure the
     box instead: shown, connected and with real width/height. */
  function onScreen(el) {
    if (!el || !el.isConnected || el.hidden) return false;
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function drawOverlay(ctx, title, line1, line2) {
    ctx.fillStyle = "rgba(7,4,15,0.66)";
    ctx.fillRect(0, 0, W, H);
    ctx.textAlign = "center";
    ctx.fillStyle = "#ece6f7";
    ctx.font = "bold 16px sans-serif";
    ctx.fillText(title, W / 2, H / 2 - 8);
    ctx.font = "11px sans-serif";
    ctx.fillStyle = "#b79cf8";
    if (line1) ctx.fillText(line1, W / 2, H / 2 + 10);
    if (line2) ctx.fillText(line2, W / 2, H / 2 + 26);
  }

  function pickGame() {
    var last = sget(LAST_KEY) || "";
    var pool = GAMES.filter(function (g) { return g !== last; });
    var name = pool[Math.floor(Math.random() * pool.length)] || GAMES[0];
    sset(LAST_KEY, name);
    return name;
  }

  /* ------------------------------------------------------------- breakout */

  var BR = { COLS: 6, BW: 44, BH: 10, GAP: 2, OX: 13, OY: 26 };

  function breakoutRows(level) { return Math.min(6, 3 + level); }

  function makeBreakout(api) {
    var ctx = api.ctx;
    var resumed = false;
    var state = null;
    var saveT = 2;

    function fresh() {
      var rows = breakoutRows(1);
      var alive = [];
      for (var r = 0; r < rows; r++) {
        var row = [];
        for (var c = 0; c < BR.COLS; c++) row.push(1);
        alive.push(row);
      }
      return {
        level: 1, score: 0, lives: 3,
        alive: alive,
        paddleX: W / 2, paddleW: 46,
        wideT: 0, slowT: 0,
        balls: [{ x: W / 2, y: H - 23, vx: 0, vy: 0, r: 3, stuck: true }],
        drops: [],
        launchT: 0.9,
        over: false
      };
    }

    function restore() {
      var raw = sget(BREAKOUT_KEY);
      if (!raw) return null;
      try {
        var d = JSON.parse(raw);
        if (!d || !d.alive || !d.alive.length || !d.balls || !d.balls.length) return null;
        if (d.over) return null;
        return d;
      } catch (e) { return null; }
    }

    function save() {
      if (!state) return;
      if (state.over) { sset(BREAKOUT_KEY, ""); return; }
      try {
        sset(BREAKOUT_KEY, JSON.stringify({
          level: state.level, score: state.score, lives: state.lives,
          alive: state.alive, paddleX: state.paddleX, paddleW: state.paddleW,
          wideT: state.wideT, slowT: state.slowT,
          balls: state.balls.map(function (b) {
            return { x: b.x, y: b.y, vx: b.vx, vy: b.vy, r: b.r, stuck: !!b.stuck };
          }),
          drops: state.drops.map(function (d) { return { x: d.x, y: d.y, kind: d.kind }; }),
          launchT: state.launchT
        }));
      } catch (e) {}
    }

    var loaded = restore();
    state = loaded || fresh();
    resumed = !!loaded;
    api.hint(HINTS.breakout);
    paint();

    function paint() {
      var best = parseInt(sget(BREAKOUT_BEST_KEY) || "0", 10) || 0;
      api.score(
        "score " + state.score + " · lives " + state.lives + " · lvl " + state.level +
        (state.over ? " · R to play again" : (resumed ? " · resumed" : ""))
      );
      return best;
    }

    function brickPos(r, c) {
      return { x: BR.OX + c * (BR.BW + BR.GAP), y: BR.OY + r * (BR.BH + BR.GAP) };
    }

    function speedFor() { return Math.min(150, 66 + state.level * 9); }

    function launch(ball) {
      var sp = speedFor();
      var ang = rand(-0.9, 0.9) - Math.PI / 2;
      ball.vx = Math.cos(ang) * sp;
      ball.vy = Math.sin(ang) * sp;
      ball.stuck = false;
    }

    function applyDrop(kind) {
      if (kind === "wide") state.wideT = Math.max(state.wideT, 12);
      else if (kind === "slow") state.slowT = Math.max(state.slowT, 8);
      else if (kind === "life") { state.lives = Math.min(5, state.lives + 1); paint(); }
      else if (kind === "multi") {
        var extra = [];
        state.balls.forEach(function (b) {
          if (b.stuck || extra.length >= 2) return;
          var sp = Math.hypot(b.vx, b.vy) || 70;
          var a = Math.atan2(b.vy, b.vx);
          extra.push({ x: b.x, y: b.y, vx: Math.cos(a + 0.5) * sp, vy: Math.sin(a + 0.5) * sp, r: b.r, stuck: false });
          extra.push({ x: b.x, y: b.y, vx: Math.cos(a - 0.5) * sp, vy: Math.sin(a - 0.5) * sp, r: b.r, stuck: false });
        });
        state.balls = state.balls.concat(extra.slice(0, 2));
      }
    }

    function tap() {
      if (state.over) return;
      state.balls.forEach(function (b) { if (b.stuck) state.launchT = 0; });
    }

    function pointer(x, y) {
      state.paddleX = clamp(x, state.paddleW / 2, W - state.paddleW / 2);
    }

    function restart() {
      state = fresh();
      resumed = false;
      sset(BREAKOUT_KEY, "");
      paint();
    }

    function step(dt) {
      if (state.over) return;
      saveT -= dt;
      if (saveT <= 0) { save(); saveT = 2; }

      state.wideT = Math.max(0, state.wideT - dt);
      state.slowT = Math.max(0, state.slowT - dt);
      var targetW = state.wideT > 0 ? 68 : 46;
      if (Math.abs(targetW - state.paddleW) > 0.1) {
        state.paddleW += (targetW - state.paddleW) * Math.min(1, dt * 8);
      } else {
        state.paddleW = targetW;
      }

      if (api.keys.left) state.paddleX -= 240 * dt;
      if (api.keys.right) state.paddleX += 240 * dt;
      state.paddleX = clamp(state.paddleX, state.paddleW / 2, W - state.paddleW / 2);

      if (state.balls.some(function (b) { return b.stuck; })) {
        state.launchT -= dt;
        if (state.launchT <= 0) {
          state.balls.forEach(function (b) { if (b.stuck) launch(b); });
        }
      }

      var slow = state.slowT > 0 ? 0.65 : 1;
      var py = H - 20;

      state.balls.forEach(function (b) {
        if (b.stuck) {
          b.x = state.paddleX;
          b.y = py - b.r;
          return;
        }
        b.x += b.vx * dt * slow;
        b.y += b.vy * dt * slow;

        if (b.x < b.r) { b.x = b.r; b.vx = Math.abs(b.vx); }
        if (b.x > W - b.r) { b.x = W - b.r; b.vx = -Math.abs(b.vx); }
        if (b.y < b.r) { b.y = b.r; b.vy = Math.abs(b.vy); }

        if (b.vy > 0 && b.y + b.r >= py && b.y - b.r <= py + 6 &&
            Math.abs(b.x - state.paddleX) <= state.paddleW / 2 + b.r) {
          b.y = py - b.r;
          var rel = clamp((b.x - state.paddleX) / (state.paddleW / 2), -1, 1);
          var sp = clamp(Math.hypot(b.vx, b.vy) * 1.015, 70, 170);
          var tilt = rel * 1.05;
          b.vx = Math.sin(tilt) * sp;
          b.vy = -Math.cos(tilt) * sp;
        }

        var hit = false;
        for (var r = 0; r < state.alive.length && !hit; r++) {
          for (var c = 0; c < BR.COLS; c++) {
            if (!state.alive[r][c]) continue;
            var p = brickPos(r, c);
            if (b.x + b.r > p.x && b.x - b.r < p.x + BR.BW &&
                b.y + b.r > p.y && b.y - b.r < p.y + BR.BH) {
              state.alive[r][c] = 0;
              state.score += 10;
              var best = parseInt(sget(BREAKOUT_BEST_KEY) || "0", 10) || 0;
              if (state.score > best) sset(BREAKOUT_BEST_KEY, String(state.score));
              var ox = Math.min(b.x + b.r - p.x, p.x + BR.BW - (b.x - b.r));
              var oy = Math.min(b.y + b.r - p.y, p.y + BR.BH - (b.y - b.r));
              if (ox < oy) b.vx = -b.vx; else b.vy = -b.vy;
              if (Math.random() < 0.16) {
                var kinds = ["wide", "multi", "life", "slow"];
                state.drops.push({
                  x: p.x + BR.BW / 2, y: p.y + BR.BH / 2,
                  kind: kinds[Math.floor(Math.random() * kinds.length)]
                });
              }
              paint();
              hit = true;
              break;
            }
          }
        }
      });

      state.balls = state.balls.filter(function (b) { return b.y - b.r <= H + 8; });

      for (var i = state.drops.length - 1; i >= 0; i--) {
        var d = state.drops[i];
        d.y += 46 * dt;
        if (d.y >= H - 30 && d.y <= H - 8 &&
            Math.abs(d.x - state.paddleX) <= state.paddleW / 2 + 8) {
          applyDrop(d.kind);
          state.drops.splice(i, 1);
          continue;
        }
        if (d.y > H + 8) state.drops.splice(i, 1);
      }

      if (!state.balls.length) {
        state.lives -= 1;
        state.drops = [];
        if (state.lives <= 0) {
          state.over = true;
          sset(BREAKOUT_KEY, "");
        } else {
          state.balls = [{ x: W / 2, y: py - 3, vx: 0, vy: 0, r: 3, stuck: true }];
          state.launchT = 1.0;
        }
        paint();
      }

      var any = state.alive.some(function (row) {
        return row.some(function (v) { return v; });
      });
      if (!any && !state.over) {
        state.level += 1;
        var rows2 = breakoutRows(state.level);
        var na = [];
        for (var rr = 0; rr < rows2; rr++) {
          var nr = [];
          for (var cc = 0; cc < BR.COLS; cc++) nr.push(1);
          na.push(nr);
        }
        state.alive = na;
        state.score += 40;
        state.balls = [{ x: W / 2, y: py - 3, vx: 0, vy: 0, r: 3, stuck: true }];
        state.drops = [];
        state.launchT = 0.9;
        paint();
        save();
      }
    }

    var COLORS = ["#b79cf8", "#f0a6d8", "#8fd8e8", "#f7c97a", "#9be3a8", "#f78ba6"];

    function draw() {
      ctx.clearRect(0, 0, W, H);

      for (var r = 0; r < state.alive.length; r++) {
        for (var c = 0; c < BR.COLS; c++) {
          if (!state.alive[r][c]) continue;
          var p = brickPos(r, c);
          ctx.fillStyle = COLORS[r % COLORS.length];
          roundRect(ctx, p.x, p.y, BR.BW, BR.BH, 2);
        }
      }

      var marks = { wide: "W", multi: "M", life: "+", slow: "S" };
      state.drops.forEach(function (d) {
        ctx.fillStyle = d.kind === "life" ? "#9be3a8" :
          d.kind === "multi" ? "#8fd8e8" :
          d.kind === "slow" ? "#f0a6d8" : "#f7c97a";
        roundRect(ctx, d.x - 7, d.y - 5, 14, 10, 2);
        ctx.fillStyle = "#150f22";
        ctx.font = "bold 8px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(marks[d.kind] || "?", d.x, d.y + 3);
      });

      ctx.fillStyle = state.wideT > 0 ? "#f7c97a" : "#b79cf8";
      roundRect(ctx, state.paddleX - state.paddleW / 2, H - 20, state.paddleW, 6, 3);

      ctx.fillStyle = "#ece6f7";
      state.balls.forEach(function (b) {
        ctx.beginPath();
        ctx.arc(b.x, b.y, b.r, 0, Math.PI * 2);
        ctx.fill();
      });

      if (state.over) {
        var best = parseInt(sget(BREAKOUT_BEST_KEY) || "0", 10) || 0;
        drawOverlay(ctx, "GAME OVER", "score " + state.score + " · best " + best,
          "press R or tap ↻ to play again");
      }
    }

    return {
      step: step,
      draw: draw,
      pointer: pointer,
      tap: tap,
      restart: restart,
      save: save,
      destroy: save
    };
  }

  /* ---------------------------------------------------------------- pong */

  function makePong(api) {
    var ctx = api.ctx;
    var s = {
      px: H / 2 - 19, cx: H / 2 - 19, bh: 38,
      ball: { x: W / 2, y: H / 2, vx: 0, vy: 0, r: 3 },
      you: 0, cpu: 0, over: false, serveT: 0.9, nextDir: Math.random() < 0.5 ? -1 : 1
    };

    api.hint(HINTS.pong);
    paint();

    function paint() {
      api.score("you " + s.you + " · cpu " + s.cpu);
    }

    function serve(dir) {
      var sp = 98;
      var ang = rand(-0.55, 0.55);
      s.ball.x = W / 2;
      s.ball.y = H / 2;
      s.ball.vx = Math.cos(ang) * sp * dir;
      s.ball.vy = Math.sin(ang) * sp;
    }

    function point() {
      paint();
      if (s.you >= 5 || s.cpu >= 5) { s.over = true; return; }
      s.nextDir = Math.random() < 0.5 ? -1 : 1;
      s.serveT = 0.9;
      s.ball.x = W / 2;
      s.ball.y = H / 2;
      s.ball.vx = 0;
      s.ball.vy = 0;
    }

    function restart() {
      s.you = 0;
      s.cpu = 0;
      s.over = false;
      s.serveT = 0.9;
      s.nextDir = Math.random() < 0.5 ? -1 : 1;
      s.ball.x = W / 2;
      s.ball.y = H / 2;
      s.ball.vx = 0;
      s.ball.vy = 0;
      s.px = H / 2 - 19;
      s.cx = H / 2 - 19;
      paint();
    }

    function pointer(x, y) {
      s.px = clamp(y - s.bh / 2, 0, H - s.bh);
    }

    function step(dt) {
      if (s.over) return;
      if (api.keys.up || api.keys.left) s.px -= 235 * dt;
      if (api.keys.down || api.keys.right) s.px += 235 * dt;
      s.px = clamp(s.px, 0, H - s.bh);

      var b = s.ball;
      var aiSpeed = 96 + (s.you + s.cpu) * 7;
      var target = b.y - s.bh / 2;
      s.cx += clamp(target - s.cx, -aiSpeed * dt, aiSpeed * dt);
      s.cx = clamp(s.cx, 0, H - s.bh);

      if (s.serveT > 0) {
        s.serveT -= dt;
        if (s.serveT <= 0) serve(s.nextDir);
        return;
      }

      b.x += b.vx * dt;
      b.y += b.vy * dt;

      if (b.y < b.r) { b.y = b.r; b.vy = Math.abs(b.vy); }
      if (b.y > H - b.r) { b.y = H - b.r; b.vy = -Math.abs(b.vy); }

      if (b.vx < 0 && b.x - b.r <= 17 && b.y + b.r >= s.px && b.y - b.r <= s.px + s.bh) {
        b.x = 12 + b.r;
        var rel = clamp((b.y - (s.px + s.bh / 2)) / (s.bh / 2), -1, 1);
        var sp = clamp(Math.hypot(b.vx, b.vy) * 1.05, 98, 220);
        var ang = rel * 0.85;
        b.vx = Math.cos(ang) * sp;
        b.vy = Math.sin(ang) * sp;
      }

      if (b.vx > 0 && b.x + b.r >= W - 17 && b.y + b.r >= s.cx && b.y - b.r <= s.cx + s.bh) {
        b.x = W - 12 - b.r;
        var rel2 = clamp((b.y - (s.cx + s.bh / 2)) / (s.bh / 2), -1, 1);
        var sp2 = clamp(Math.hypot(b.vx, b.vy) * 1.05, 98, 220);
        var ang2 = rel2 * 0.85;
        b.vx = -Math.cos(ang2) * sp2;
        b.vy = Math.sin(ang2) * sp2;
      }

      if (b.x < -b.r - 4) { s.cpu += 1; point(); }
      else if (b.x > W + b.r + 4) { s.you += 1; point(); }
    }

    function draw() {
      ctx.clearRect(0, 0, W, H);

      ctx.strokeStyle = "rgba(183, 156, 248, 0.25)";
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 5]);
      ctx.beginPath();
      ctx.moveTo(W / 2, 6);
      ctx.lineTo(W / 2, H - 6);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = "#b79cf8";
      roundRect(ctx, 12, s.px, 5, s.bh, 2);
      ctx.fillStyle = "#f0a6d8";
      roundRect(ctx, W - 17, s.cx, 5, s.bh, 2);

      ctx.fillStyle = "#ece6f7";
      ctx.beginPath();
      ctx.arc(s.ball.x, s.ball.y, s.ball.r, 0, Math.PI * 2);
      ctx.fill();

      if (s.over) {
        var won = s.you > s.cpu;
        drawOverlay(ctx, won ? "YOU WIN" : "CPU WINS", "you " + s.you + " · cpu " + s.cpu,
          "press R or tap ↻ to play again");
      }
    }

    return { step: step, draw: draw, pointer: pointer, restart: restart };
  }

  /* -------------------------------------------------------------- galaga */

  function makeGalaga(api) {
    var ctx = api.ctx;
    var FORM = { ox: 52, oy: 26, gapX: 46, gapY: 22, cols: 5, rows: 3 };

    function spawn(s) {
      s.enemies = [];
      for (var r = 0; r < FORM.rows; r++) {
        for (var c = 0; c < FORM.cols; c++) {
          s.enemies.push({
            hx: FORM.ox + c * FORM.gapX, hy: FORM.oy + r * FORM.gapY,
            x: FORM.ox + c * FORM.gapX, y: FORM.oy + r * FORM.gapY,
            alive: true, diving: false, vx: 0, vy: 0
          });
        }
      }
      s.t = 0;
    }

    function newState() {
      var s = {
        shipX: W / 2, targetX: null, bullets: [], bombs: [], enemies: [],
        lives: 3, score: 0, t: 0, fireCd: 0,
        bombT: 1.4, diveT: rand(2.2, 4.0), invT: 1.4, over: false
      };
      spawn(s);
      return s;
    }

    var s = newState();

    api.hint(HINTS.galaga);
    paint();

    function paint() {
      api.score("score " + s.score + " · lives " + s.lives);
    }

    function restart() {
      s = newState();
      paint();
    }

    /* The pointer sets where the ship is heading, not where it is. Writing straight to shipX
       on every move made the ship teleport to the finger, so it now chases the mark at a
       capped speed and eases the last stretch. */
    function pointer(x) {
      s.targetX = clamp(x, 14, W - 14);
    }

    function tap() {
      if (s.over || s.fireCd > 0 || s.bullets.length >= 3) return;
      s.bullets.push({ x: s.shipX, y: H - 24 });
      s.fireCd = 0.26;
    }

    function hitPlayer() {
      if (s.over) return;
      s.lives -= 1;
      s.invT = 1.6;
      s.bombs = [];
      s.shipX = W / 2;
      s.targetX = null;
      s.enemies.forEach(function (e) { e.diving = false; e.vy = 0; });
      if (s.lives <= 0) s.over = true;
      paint();
    }

    function step(dt) {
      if (s.over) return;
      s.t += dt;
      s.fireCd = Math.max(0, s.fireCd - dt);
      s.invT = Math.max(0, s.invT - dt);
      /* Auto-fire: the ship shoots on its own whenever it has a free slot, so a touch
         player does not have to tap to fire as well as drag to move. */
      if (s.fireCd <= 0) tap();

      if (api.keys.left || api.keys.right) {
        /* A key is a direct hold, so it cancels any pointer mark still being chased. */
        s.targetX = null;
        if (api.keys.left) s.shipX -= 220 * dt;
        if (api.keys.right) s.shipX += 220 * dt;
      }
      if (s.targetX !== null) {
        var gap = s.targetX - s.shipX;
        var reach = 320 * dt;                 /* px this frame at full tilt */
        if (Math.abs(gap) <= Math.max(reach, 0.5)) {
          s.shipX = s.targetX;
          s.targetX = null;                   /* arrived */
        } else {
          /* Ease toward the mark but never faster than the cap: quick to follow, no jolt. */
          s.shipX += clamp(gap * Math.min(1, dt * 14), -reach, reach);
        }
      }
      s.shipX = clamp(s.shipX, 14, W - 14);

      var sway = Math.sin(s.t * 0.9) * 10;
      var descent = Math.min(34, s.t * 1.3);
      var formBottom = 0;

      s.enemies.forEach(function (e) {
        if (!e.alive) return;
        if (e.diving) {
          e.vy += 60 * dt;
          e.vx = clamp((s.shipX - e.x) * 0.9, -70, 70);
          e.x += e.vx * dt;
          e.y += e.vy * dt;
          if (e.y > H + 14) {
            e.diving = false;
            e.vy = 0;
            e.x = e.hx + sway;
            e.y = e.hy + descent;
          }
        } else {
          e.x = e.hx + sway;
          e.y = e.hy + descent;
        }
        if (e.y > formBottom) formBottom = e.y;
      });

      if (formBottom > H - 46 && s.invT <= 0) {
        hitPlayer();
        s.t = Math.max(0, s.t - 22);
      }

      s.diveT -= dt;
      if (s.diveT <= 0) {
        var pool = s.enemies.filter(function (e) { return e.alive && !e.diving; });
        if (pool.length) {
          var pick = pool[Math.floor(Math.random() * pool.length)];
          pick.diving = true;
          pick.vy = 20;
        }
        s.diveT = rand(2.2, 4.4);
      }

      s.bombT -= dt;
      if (s.bombT <= 0) {
        var shooters = s.enemies.filter(function (e) { return e.alive && !e.diving; });
        if (shooters.length) {
          var sh = shooters[Math.floor(Math.random() * shooters.length)];
          s.bombs.push({ x: sh.x, y: sh.y + 6, vy: 74 });
        }
        s.bombT = rand(0.9, 1.9);
      }

      for (var i = s.bullets.length - 1; i >= 0; i--) {
        var b = s.bullets[i];
        b.y -= 260 * dt;
        if (b.y < -6) { s.bullets.splice(i, 1); continue; }
        for (var j = 0; j < s.enemies.length; j++) {
          var e2 = s.enemies[j];
          if (!e2.alive) continue;
          if (Math.abs(b.x - e2.x) < 10 && Math.abs(b.y - e2.y) < 9) {
            e2.alive = false;
            s.score += e2.diving ? 30 : 20;
            s.bullets.splice(i, 1);
            paint();
            break;
          }
        }
      }

      for (var k = s.bombs.length - 1; k >= 0; k--) {
        var bo = s.bombs[k];
        bo.y += bo.vy * dt;
        if (bo.y > H + 6) { s.bombs.splice(k, 1); continue; }
        if (s.invT <= 0 && Math.abs(bo.x - s.shipX) < 9 && bo.y > H - 26) {
          s.bombs.splice(k, 1);
          hitPlayer();
        }
      }

      if (s.invT <= 0) {
        for (var n = 0; n < s.enemies.length; n++) {
          var e3 = s.enemies[n];
          if (e3.alive && e3.diving && Math.abs(e3.x - s.shipX) < 12 && e3.y > H - 30) {
            hitPlayer();
            break;
          }
        }
      }

      var left = s.enemies.some(function (e4) { return e4.alive; });
      if (!left) {
        s.score += 40;
        spawn(s);
        s.bombT = 1.2;
        s.diveT = rand(2.0, 3.5);
        s.invT = Math.max(s.invT, 0.6);
        paint();
      }
    }

    function draw() {
      ctx.clearRect(0, 0, W, H);

      s.enemies.forEach(function (e) {
        if (!e.alive) return;
        ctx.fillStyle = e.diving ? "#f7c97a" : "#f0a6d8";
        ctx.beginPath();
        ctx.moveTo(e.x, e.y - 7);
        ctx.lineTo(e.x + 8, e.y);
        ctx.lineTo(e.x, e.y + 7);
        ctx.lineTo(e.x - 8, e.y);
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = "#150f22";
        ctx.fillRect(e.x - 3, e.y - 2, 2, 2);
        ctx.fillRect(e.x + 1, e.y - 2, 2, 2);
      });

      ctx.fillStyle = "#ece6f7";
      s.bullets.forEach(function (b) { ctx.fillRect(b.x - 1, b.y - 5, 2, 8); });

      ctx.fillStyle = "#f78ba6";
      s.bombs.forEach(function (b) {
        ctx.beginPath();
        ctx.arc(b.x, b.y, 2.5, 0, Math.PI * 2);
        ctx.fill();
      });

      if (!(s.invT > 0 && Math.floor(s.t * 12) % 2)) {
        ctx.fillStyle = "#8fd8e8";
        ctx.beginPath();
        ctx.moveTo(s.shipX, H - 30);
        ctx.lineTo(s.shipX + 11, H - 14);
        ctx.lineTo(s.shipX - 11, H - 14);
        ctx.closePath();
        ctx.fill();
      }

      if (s.over) {
        drawOverlay(ctx, "GAME OVER", "score " + s.score + " · press R or ↻", "");
      }
    }

    return { step: step, draw: draw, pointer: pointer, tap: tap, restart: restart };
  }

  /* --------------------------------------------------------------- shell */

  function makeParts(host, title, hintText) {
    var head = document.createElement("div");
    head.className = "wg-head";
    var tEl = document.createElement("span");
    tEl.className = "wg-title";
    tEl.textContent = "Wait arcade · " + title;
    var scoreEl = document.createElement("span");
    scoreEl.className = "wg-score";
    var restartBtn = document.createElement("button");
    restartBtn.type = "button";
    restartBtn.className = "wg-restart";
    restartBtn.textContent = "↻";
    restartBtn.title = "Restart game";
    restartBtn.setAttribute("aria-label", "Restart game");
    head.append(tEl, scoreEl, restartBtn);

    var canvas = document.createElement("canvas");
    canvas.className = "wg-canvas";
    canvas.width = W;
    canvas.height = H;
    canvas.tabIndex = 0;
    canvas.setAttribute("aria-label", "Wait game");

    var hint = document.createElement("p");
    hint.className = "wg-hint";
    hint.textContent = hintText;

    host.append(head, canvas, hint);
    return { head: head, score: scoreEl, canvas: canvas, hint: hint, restart: restartBtn };
  }

  function startGame(host, name) {
    if (current) {
      var prev = current;
      current = null;
      try { prev.destroy(); } catch (e) {}
    }
    host.replaceChildren();

    var parts = makeParts(host, TITLES[name] || name, HINTS[name] || "");
    var canvas = parts.canvas;
    var ctx = canvas.getContext("2d");
    if (!ctx) return;

    var keys = { left: false, right: false, up: false, down: false };
    var api = {
      ctx: ctx,
      keys: keys,
      score: function (txt) { parts.score.textContent = txt; },
      hint: function (txt) { parts.hint.textContent = txt; }
    };

    var game;
    if (name === "breakout") game = makeBreakout(api);
    else if (name === "pong") game = makePong(api);
    else game = makeGalaga(api);

    /* On a phone there is no R key, so the same restart is a real button in the header. It is
       wired here, once the game object exists, and hands focus back to the canvas so the arrow
       keys still reach the game. */
    if (parts.restart) {
      parts.restart.addEventListener("click", function (ev) {
        ev.stopPropagation();
        try { if (game.restart) game.restart(); } catch (e) {}
        try { canvas.focus({ preventScroll: true }); } catch (e) {}
      });
    }

    function fit() {
      var cssW = canvas.clientWidth;
      if (!cssW) return;
      var dpr = Math.min(window.devicePixelRatio || 1, 2);
      var cssH = Math.round(cssW * (H / W));
      canvas.style.height = cssH + "px";
      canvas.width = Math.round(cssW * dpr);
      canvas.height = Math.round(cssH * dpr);
      var k = dpr * (cssW / W);
      ctx.setTransform(k, 0, 0, k, 0, 0);
    }
    if ("ResizeObserver" in window) {
      new ResizeObserver(function () { fit(); }).observe(canvas);
    }
    window.addEventListener("resize", fit);
    fit();

    function pointerAt(ev) {
      var r = canvas.getBoundingClientRect();
      if (!r.width) return;
      var x = ((ev.clientX - r.left) / r.width) * W;
      var y = ((ev.clientY - r.top) / r.height) * H;
      if (game.pointer) game.pointer(x, y);
    }

    canvas.addEventListener("pointermove", pointerAt);
    canvas.addEventListener("pointerdown", function (ev) {
      pointerAt(ev);
      try { canvas.focus({ preventScroll: true }); } catch (e) {}
      if (game.tap) game.tap();
    });

    canvas.addEventListener("keydown", function (ev) {
      var k = ev.key;
      if (k === "ArrowLeft" || k === "a" || k === "A") { keys.left = true; ev.preventDefault(); }
      else if (k === "ArrowRight" || k === "d" || k === "D") { keys.right = true; ev.preventDefault(); }
      else if (k === "ArrowUp" || k === "w" || k === "W") { keys.up = true; ev.preventDefault(); }
      else if (k === "ArrowDown" || k === "s" || k === "S") { keys.down = true; ev.preventDefault(); }
      else if (k === " " || ev.code === "Space") { if (game.tap) game.tap(); ev.preventDefault(); }
      else if (k === "r" || k === "R") { if (game.restart) game.restart(); }
    });

    canvas.addEventListener("keyup", function (ev) {
      var k = ev.key;
      if (k === "ArrowLeft" || k === "a" || k === "A") keys.left = false;
      else if (k === "ArrowRight" || k === "d" || k === "D") keys.right = false;
      else if (k === "ArrowUp" || k === "w" || k === "W") keys.up = false;
      else if (k === "ArrowDown" || k === "s" || k === "S") keys.down = false;
    });

    canvas.addEventListener("blur", function () {
      keys.left = keys.right = keys.up = keys.down = false;
    });

    current = {
      name: name,
      host: host,
      step: function (dt) { game.step(dt); },
      draw: function () { game.draw(); },
      save: game.save ? function () { try { game.save(); } catch (e) {} } : null,
      destroy: function () {
        window.removeEventListener("resize", fit);
        try { if (game.destroy) game.destroy(); } catch (e) {}
      }
    };
  }

  var last = 0;
  function loop(now) {
    var t = now / 1000;
    if (current && !document.hidden && onScreen(current.host)) {
      var dt = last ? Math.min(0.05, t - last) : 0.016;
      last = t;
      try {
        current.step(dt);
        current.draw();
      } catch (e) {
        if (!loop.warned) { loop.warned = true; console.error("wait game:", e); }
      }
    } else {
      last = t;
    }
    requestAnimationFrame(loop);
  }
  requestAnimationFrame(loop);

  function teardown() {
    var el = document.getElementById("wg-float");
    if (current) {
      var stop = current;
      current = null;
      try { stop.destroy(); } catch (e) {}
    }
    if (el) el.remove();
  }

  /* ---------------------------------------------------------------- quiz */

  function nop() {}

  function worldId() {
    return (document.body.getAttribute("data-world") || "").trim();
  }

  /* The scene the reader is in, when there is one. The quiz asks the scene for its own
     questions first - a query about the character standing in front of you is worth more
     than general trivia. */
  function sceneId() {
    var el = document.querySelector(".stage[data-scene-id]");
    return (el && el.dataset.sceneId) || "";
  }

  function fetchQuiz(done) {
    var wid = worldId();
    if (!wid) { done(null); return; }
    var sid = sceneId();
    fetch("/worlds/" + wid + "/quiz/next" + (sid ? "?scene=" + sid : ""), { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { done(d && d.id ? d : null); })
      .catch(function () { done(null); });
  }

  function stopCurrent() {
    if (!current) return;
    var prev = current;
    current = null;
    try { prev.destroy(); } catch (e) {}
  }

  function addClose(el, onClose) {
    var head = el.querySelector(".wg-head");
    if (!head || head.querySelector(".wg-x")) return;
    var x = document.createElement("button");
    x.type = "button";
    x.className = "wg-x";
    x.textContent = "\u2715";
    x.setAttribute("aria-label", "Hide the quiz and games for ten minutes");
    x.title = "Hide for 10 minutes";
    x.addEventListener("click", function () {
      /* The X is a snooze now, not a per-turn dismiss: one click keeps the quiz and the
         mini-games away for ten minutes instead of popping back on the very next message. */
      snooze();
      if (typeof window.toast === "function") {
        window.toast("Quiz and games hidden for 10 minutes.");
      }
      if (onClose) { onClose(); return; }
      dismissed = true;
      teardown();
    });
    head.append(x);
  }

  /* A footer offering the next question, the arcade, or a way out. */
  function quizFoot(host, onClose) {
    var foot = document.createElement("div");
    foot.className = "wg-quiz-foot";
    var more = document.createElement("button");
    more.type = "button";
    more.className = "wg-link";
    more.textContent = "Next question";
    more.addEventListener("click", function () {
      more.disabled = true;
      fetchQuiz(function (next) {
        if (next) startQuiz(host, next, onClose);
        else startGame(host, pickGame());
        addClose(host, onClose);
      });
    });
    var game = document.createElement("button");
    game.type = "button";
    game.className = "wg-link";
    game.textContent = "Play a game";
    game.addEventListener("click", function () {
      startGame(host, pickGame());
      addClose(host, onClose);
    });
    foot.append(more, game);
    return foot;
  }

  function settleQuizFoot(host, note, onClose) {
    var old = host.querySelector(".wg-quiz-foot");
    if (old) old.remove();
    if (note) note.after(quizFoot(host, onClose));
  }

  /* The quiz panel: one question about one character, a button per answer. Answering is not
     scored - the pick is written onto the entry as a settled fact, which is the point.

     Skipping is two different things. "Skip" discards the question for good. "Ask me again
     later" sets it aside and leaves it: it is rewritten with fresh choices after a later
     reply, never in the moment, so skipping never leaves a wait hanging on a model call. */
  function startQuiz(host, q, onClose) {
    stopCurrent();
    host.replaceChildren();

    var head = document.createElement("div");
    head.className = "wg-head";
    var tEl = document.createElement("span");
    tEl.className = "wg-title";
    tEl.textContent = "World quiz";
    var who = document.createElement("span");
    who.className = "wg-score";
    who.textContent = (q && q.entity_name) || "";
    head.append(tEl, who);

    if (!q) {
      var loading = document.createElement("p");
      loading.className = "wg-hint";
      loading.textContent = "Finding a question\u2026";
      host.append(head, loading);
      current = { name: "quiz", host: host, step: nop, draw: nop, save: null, destroy: nop,
        pending: true };
      return;
    }

    var stem = document.createElement("p");
    stem.className = "wg-quiz-q";
    stem.textContent = q.question;

    /* The entry line this question grew out of, quoted underneath it. Without it the panel
       asked about a person from nowhere; with it the writer can see what the guess is based
       on and answer against the text rather than the question's own framing. */
    var basis = null;
    if (q.basis && String(q.basis).trim()) {
      basis = document.createElement("blockquote");
      basis.className = "wg-quiz-basis";
      basis.textContent = String(q.basis).trim();
    }

    var list = document.createElement("div");
    list.className = "wg-quiz-choices";

    var note = document.createElement("p");
    note.className = "wg-hint wg-quiz-note";
    note.textContent = "Pick the answer that fits, or write your own \u2014 it becomes a settled " +
      "fact about " + (q.entity_name || "them") + ".";

    var choices = (q.choices || []).filter(function (c) { return String(c || "").trim(); });
    choices.forEach(function (text, i) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "wg-choice";
      b.textContent = text;
      b.addEventListener("click", function (ev) {
        ev.preventDefault();
        answerQuiz(host, q, i, list, note, onClose);
      });
      list.append(b);
    });

    /* The player can always write their own answer instead of picking one: the offered lines
       are only guesses, and the fact that lands on the entry is whatever they actually meant. */
    var custom = document.createElement("div");
    custom.className = "wg-quiz-custom";
    var input = document.createElement("input");
    input.type = "text";
    input.className = "wg-quiz-input";
    input.placeholder = "Or write your own answer\u2026";
    input.setAttribute("aria-label", "Your own answer");
    input.autocomplete = "off";
    var add = document.createElement("button");
    add.type = "button";
    add.className = "wg-choice wg-quiz-add";
    add.textContent = "Use my answer";
    add.addEventListener("click", function (ev) {
      ev.preventDefault();
      answerQuiz(host, q, -1, list, note, onClose, input.value);
    });
    input.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter") return;
      ev.preventDefault();
      answerQuiz(host, q, -1, list, note, onClose, input.value);
    });
    custom.append(input, add);

    var skipRow = document.createElement("div");
    skipRow.className = "wg-quiz-foot";
    var skip = document.createElement("button");
    skip.type = "button";
    skip.className = "wg-link";
    skip.textContent = "Skip";
    skip.title = "Discard this question for good";
    skip.addEventListener("click", function () { skipQuiz(host, q, false, list, note, onClose); });
    var later = document.createElement("button");
    later.type = "button";
    later.className = "wg-link";
    later.textContent = "Ask me again later";
    later.title = "Skip now; it comes back with fresh choices after a later reply";
    later.addEventListener("click", function () { skipQuiz(host, q, true, list, note, onClose); });
    var nuke = document.createElement("button");
    nuke.type = "button";
    nuke.className = "wg-link wg-quiz-nuke";
    nuke.textContent = "Remove that text";
    nuke.title = "Delete the entry text this question grew out of, and discard the question";
    nuke.addEventListener("click", function () { nukeQuiz(host, q, note, onClose); });
    skipRow.append(skip, later, nuke);

    host.append(head, stem);
    if (basis) host.append(basis);
    host.append(list, custom, note, skipRow);
    current = { name: "quiz", host: host, step: nop, draw: nop, save: null, destroy: nop,
      pending: true };
  }

  function skipQuiz(host, q, regen, list, note, onClose) {
    var buttons = Array.prototype.slice.call(host.querySelectorAll(".wg-choice, .wg-quiz-add"));
    if (buttons.length && buttons[0].disabled) return;
    buttons.forEach(function (b) { b.disabled = true; });
    var input = host.querySelector(".wg-quiz-input");
    if (input) input.disabled = true;
    fetch("/worlds/" + worldId() + "/quiz/" + q.id + "/skip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ regen: !!regen }),
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) {
          note.textContent = "That did not skip \u2014 try again.";
          buttons.forEach(function (b) { b.disabled = false; });
          return;
        }
        note.textContent = regen
          ? "Set aside \u2014 it comes back with fresh choices after a later reply."
          : "Discarded.";
        if (current && current.host === host) current.pending = false;
        settleQuizFoot(host, note, onClose);
      })
      .catch(function () {
        note.textContent = "That did not skip \u2014 try again.";
        buttons.forEach(function (b) { b.disabled = false; });
        if (input) input.disabled = false;
      });
  }

  /* "Nah, remove that altogether": the question grew out of a line in the entry that is
     nonsense, so the line is deleted from the entry and the question is discarded with it.
     Skipping alone left the broken line in place, and the next batch quoted it again. */
  function nukeQuiz(host, q, note, onClose) {
    var buttons = Array.prototype.slice.call(
      host.querySelectorAll(".wg-choice, .wg-quiz-add, .wg-link")
    );
    if (buttons.length && buttons[0].disabled) return;
    buttons.forEach(function (b) { b.disabled = true; });
    var input = host.querySelector(".wg-quiz-input");
    if (input) input.disabled = true;
    fetch("/worlds/" + worldId() + "/quiz/" + q.id + "/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) {
          note.textContent = "That did not go through \u2014 try again.";
          buttons.forEach(function (b) { b.disabled = false; });
          if (input) input.disabled = false;
          return;
        }
        note.textContent = d.removed
          ? "Deleted from " + (q.entity_name || "the entry") + " and discarded."
          : "Discarded \u2014 nothing in the entry matched that line.";
        if (current && current.host === host) current.pending = false;
        settleQuizFoot(host, note, onClose);
      })
      .catch(function () {
        note.textContent = "That did not go through \u2014 try again.";
        buttons.forEach(function (b) { b.disabled = false; });
        if (input) input.disabled = false;
      });
  }

  function answerQuiz(host, q, index, list, note, onClose, customText) {
    var buttons = Array.prototype.slice.call(host.querySelectorAll(".wg-choice, .wg-quiz-add"));
    if (buttons.length && buttons[0].disabled) return;
    var text = (customText || "").trim();
    if (index < 0 && !text) {
      note.textContent = "Type your answer first.";
      return;
    }
    buttons.forEach(function (b, i) {
      b.disabled = true;
      if (index >= 0 && i === index) b.classList.add("picked");
    });
    var input = host.querySelector(".wg-quiz-input");
    if (input) input.disabled = true;
    note.textContent = "Settling\u2026";

    var payload = text ? { text: text } : { choice: index };
    fetch("/worlds/" + worldId() + "/quiz/" + q.id + "/answer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) {
          note.textContent = "That did not save \u2014 try again.";
          buttons.forEach(function (b) { b.disabled = false; });
          if (input) input.disabled = false;
          return;
        }
        note.textContent = d.saved === false
          ? "Noted, but the entry could not be updated."
          : "Settled \u2014 written onto " + (q.entity_name || "the entry") + ".";
        if (current && current.host === host) current.pending = false;
        settleQuizFoot(host, note, onClose);
      })
      .catch(function () {
        note.textContent = "That did not save \u2014 try again.";
        buttons.forEach(function (b) { b.disabled = false; });
        if (input) input.disabled = false;
      });
  }

  /* Half the waits open a quiz question, half open the arcade. A coin is tossed per panel so
     the same reader gets both across a session rather than one of them forever; `WAIT_QUIZ`
     off removes the quiz side entirely and the arcade stays. */
  function wantQuiz() {
    if (window.WAIT_QUIZ === false || !worldId()) return false;
    return Math.random() < 0.5;
  }

  /* Mount the panel into any host: a queued quiz question if there is one and the coin says
     quiz, else the arcade. Used by the floating wait panel and by the beat player's own
     arcade button. */
  function openPanel(host, onClose) {
    host.replaceChildren();
    if (wantQuiz()) {
      startQuiz(host, null, onClose);
      fetchQuiz(function (q) {
        if (!host.isConnected) return;
        if (q) startQuiz(host, q, onClose);
        else startGame(host, pickGame());
        addClose(host, onClose);
      });
    } else {
      startGame(host, pickGame());
      addClose(host, onClose);
    }
  }

  function ensureFloat() {
    var el = document.getElementById("wg-float");
    if (el) return el;
    el = document.createElement("aside");
    el.className = "wg wg-float";
    el.id = "wg-float";
    el.setAttribute("data-wait-game", "");
    el.dataset.wgReady = "1";
    document.body.append(el);
    openPanel(el, null);
    return el;
  }

  function waitingOnPage() {
    var els = document.querySelectorAll("[data-wait-job]");
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (!(el.dataset.waitJob || "").trim()) continue;
      if (!onScreen(el)) continue;
      return true;
    }
    return false;
  }

  function maybeFloat() {
    var waiting = waitingOnPage();
    if (!waiting) {
      hadWait = false;
      dismissed = false;
      /* A quiz the reader has not answered yet keeps the popup up: the wait ending must not
         take the question away before it has been settled. */
      if (current && current.name === "quiz" && current.pending) return;
      if (document.getElementById("wg-float")) teardown();
      return;
    }
    hadWait = true;
    if (window.WAIT_GAME === false) return;
    /* The reader's X snoozes the popup for ten minutes: no quiz and no mini-game on the next
       waits until it runs out. The game button still opens the panel on demand. */
    if (snoozedUntil()) return;
    if (dismissed) return;
    if (document.querySelector(".wg:not(.wg-float)")) return;
    if (!document.getElementById("wg-float")) ensureFloat();
  }

  function mount(host) {
    if (!host || host.dataset.wgReady) return;
    host.dataset.wgReady = "1";
    startGame(host, host.dataset.wgForce || pickGame());
  }

  function scan() {
    if (window.WAIT_GAME === false) return;
    Array.prototype.forEach.call(document.querySelectorAll("[data-wait-game]"), function (el) {
      if (el.id === "wg-float") return;
      mount(el);
    });
  }

  function sync() {
    scan();
    maybeFloat();
  }

  window.WaitGame = {
    mount: mount,
    scan: scan,
    sync: sync,
    openPanel: openPanel,
    /* Whether the reader has hidden the quiz and games with their X, and for how long. */
    snoozed: function () { return snoozedUntil() > 0; },
    snooze: snooze,
    /* Whether a quiz question is still waiting for the reader to answer it. */
    quizPending: function () {
      return !!(current && current.name === "quiz" && current.pending);
    },
    /* Drop whatever is mounted without touching the page's own wait float. */
    release: function () {
      if (!current) return;
      var stop = current;
      current = null;
      try { stop.destroy(); } catch (e) {}
    },
  };

  function saveCurrent() {
    if (current && current.save) current.save();
  }
  addEventListener("pagehide", saveCurrent);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) saveCurrent();
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", sync);
  } else {
    sync();
  }

  var timer = 0;
  if ("MutationObserver" in window) {
    new MutationObserver(function () {
      clearTimeout(timer);
      timer = setTimeout(sync, 120);
    }).observe(document.body, {
      childList: true, subtree: true, attributes: true,
      attributeFilter: ["hidden", "data-wait-job", "data-wait-game"]
    });
  }
  setInterval(maybeFloat, 700);
})();
