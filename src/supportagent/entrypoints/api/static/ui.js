// Small enhancements on every page. Served from /static (CSP: script-src 'self').
// The pages work without it: this adds keyboard triage and the replay's filters.
(function () {
  "use strict";
  const typing = (e) => e.target.closest("input, select, textarea") || e.metaKey || e.ctrlKey || e.altKey;
  const store = {
    get(k) { try { return JSON.parse(sessionStorage.getItem(k) || "null"); } catch (_) { return null; } },
    set(k, v) { try { sessionStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* private mode */ } },
  };

  // --- the cases queue: J/K to move, Enter to open; the order is kept for the case page ----
  const queue = document.querySelector("[data-queue]");
  if (queue) {
    const rows = Array.from(queue.querySelectorAll("tbody tr[data-href]"));
    store.set("sa.queue", rows.map((r) => r.dataset.href));
    let at = -1;
    const show = (i) => {
      if (!rows.length) return;
      rows.forEach((r) => r.classList.remove("is-current"));
      at = Math.min(Math.max(i, 0), rows.length - 1);
      rows[at].classList.add("is-current");
      rows[at].scrollIntoView({ block: "nearest" });
    };
    rows.forEach((r, i) => r.addEventListener("click", (e) => {
      if (e.target.closest("a, button")) return;
      location.href = r.dataset.href;
    }));
    document.addEventListener("keydown", (e) => {
      if (typing(e)) return;
      if (e.key === "j") show(at + 1);
      else if (e.key === "k") show(at - 1);
      else if (e.key === "Enter" && at >= 0) location.href = rows[at].dataset.href;
      else return;
      e.preventDefault();
    });
  }

  // --- a case page: J/K walk the queue the person came from ---------------------------------
  const head = document.querySelector("[data-case]");
  const order = store.get("sa.queue");
  if (head && Array.isArray(order)) {
    const here = order.indexOf(location.pathname);
    if (here >= 0) {
      const keys = document.querySelector("[data-case-keys]");
      if (keys) keys.hidden = false;
      document.addEventListener("keydown", (e) => {
        if (typing(e)) return;
        const next = e.key === "j" ? order[here + 1] : e.key === "k" ? order[here - 1] : null;
        if (next) { e.preventDefault(); location.href = next; }
      });
    }
  }

  // --- the replay: bars on one time axis, kind toggles, a text filter, expand a step -------
  const replay = document.querySelector("[data-replay]");
  if (replay) {
    const list = replay.querySelector("ol.steps-list");
    const items = Array.from(list.children);
    const total = Math.max(1, Number(list.dataset.total) || 0, ...items.map((li) => Number(li.dataset.at) + Number(li.dataset.ms)));
    items.forEach((li) => {
      const bar = li.querySelector(".bar i");
      bar.style.setProperty("--x", (100 * Number(li.dataset.at)) / total + "%");
      bar.style.setProperty("--w", (100 * Number(li.dataset.ms)) / total + "%");
      const toggle = () => li.classList.toggle("open");
      li.addEventListener("click", toggle);
      li.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });
    });
    const filter = replay.querySelector("[data-replay-filter]");
    const count = replay.querySelector("[data-replay-count]");
    const kinds = Array.from(replay.querySelectorAll("button[data-kind]"));
    const apply = () => {
      const q = filter.value.trim().toLowerCase();
      const off = new Set(kinds.filter((b) => b.getAttribute("aria-pressed") === "false").map((b) => b.dataset.kind));
      let n = 0;
      items.forEach((li) => {
        const hide = off.has(li.dataset.kind) || (q && !li.textContent.toLowerCase().includes(q));
        li.hidden = !!hide;
        if (!hide) n++;
      });
      count.textContent = n === items.length ? n + " steps" : n + " of " + items.length + " steps";
    };
    kinds.forEach((b) => b.addEventListener("click", () => {
      b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") === "false"));
      apply();
    }));
    filter.addEventListener("input", apply);
  }

  // --- a case's outcome: the seal stays off until the form has what the server asks for ----
  // The server checks the same rules; this only says what is missing before a round trip.
  const outcome = document.querySelector("form[data-outcome]");
  if (outcome) {
    const button = outcome.querySelector("button[type=submit]");
    const needs = outcome.querySelector("[data-outcome-needs]");
    const pick = (sel) => outcome.querySelector(sel);
    const check = () => {
      const missing = [];
      const mark = (el, bad) => {
        if (!el) return;
        el.classList.toggle("needs-input", bad);
        if (bad) missing.push(el.dataset.need);
      };
      const box = (el) => el && el.closest("[data-need]");
      const falseAlarm = !!(pick("input[name=false_alarm]") || {}).checked;
      const cls = pick("select[name=classification]");
      const sev = pick("select[name=severity]");
      const cause = pick("input[name=cause]");
      mark(box(cls), !!cls && !falseAlarm && !cls.value);
      mark(box(sev), !!sev && !falseAlarm && !sev.value);
      mark(box(cause), !!cause && !falseAlarm && !pick("input[name=cause]:checked"));
      let steps = 0;
      outcome.querySelectorAll(".step-row[data-need]").forEach((row) => {
        const [kind, target] = row.querySelectorAll("select");
        if (kind.value && target.value) steps += 1;
        mark(row, !!kind.value !== !!target.value);
      });
      const by = pick("select[name=confirmed_by]");
      const which = pick("select[name=check]");
      mark(box(by), !!by && steps > 0 && !by.value);
      mark(box(which), !!which && !!by && by.value === "check" && !which.value);
      button.disabled = missing.length > 0;
      needs.hidden = missing.length === 0;
      needs.textContent = missing.length ? "Still needed: " + missing.join("; ") + "." : "";
    };
    outcome.addEventListener("change", check);
    outcome.addEventListener("input", check);
    check();
  }
})();
