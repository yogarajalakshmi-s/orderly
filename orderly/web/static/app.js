// Orderly demo UI. Plain JS, no build step.
(function () {
  "use strict";

  const NAIVE = "#3b5bdb";
  const ORDERLY = "#5bb98b";
  const MUTED = "#6b7280";
  const GRID = "#eef0f3";

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") node.className = v;
      else node.setAttribute(k, v);
    }
    for (const child of [].concat(children || [])) {
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function plural(n, word) {
    return `${n} ${word}${n === 1 ? "" : "s"}`;
  }

  function time(iso) {
    return new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "medium" });
  }

  // ---- Overview chart ----------------------------------------------------------

  // Thin dashed vertical line at x = 1: the correct number of orders.
  const correctLine = {
    id: "correctLine",
    afterDatasetsDraw(chart) {
      const x = chart.scales.x.getPixelForValue(1);
      const { top, bottom } = chart.chartArea;
      const ctx = chart.ctx;
      ctx.save();
      ctx.strokeStyle = "#111";
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, bottom);
      ctx.stroke();
      ctx.restore();
    },
  };

  // The count just past the end of each bar. An Orderly run that stopped for a person
  // says so: "1 · sent to a person".
  const barValues = (rows) => ({
    id: "barValues",
    afterDatasetsDraw(chart) {
      const ctx = chart.ctx;
      ctx.save();
      ctx.font = "600 12px -apple-system, BlinkMacSystemFont, Inter, sans-serif";
      ctx.fillStyle = "#111";
      ctx.textBaseline = "middle";
      chart.data.datasets.forEach((dataset, i) => {
        chart.getDatasetMeta(i).data.forEach((bar, j) => {
          const value = dataset.data[j];
          if (value === null || value === undefined) return;
          const outcome = i === 1 ? rows[j].orderly_outcome : null;
          const note = { needs_human: " · sent to a person", decided_by_person: " · decided by a person" }[outcome] || "";
          ctx.fillText(`${value}${note}`, bar.x + 6, bar.y);
        });
      });
      ctx.restore();
    },
  });

  function renderOrdersChart(canvasId, rows) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || typeof Chart === "undefined") return;
    const max = Math.max(2, ...rows.flatMap((r) => [r.naive || 0, r.orderly || 0]));
    new Chart(canvas, {
      type: "bar",
      data: {
        labels: rows.map((r) => r.label),
        datasets: [
          { label: "Naive agent", data: rows.map((r) => r.naive), backgroundColor: NAIVE },
          { label: "Orderly", data: rows.map((r) => r.orderly), backgroundColor: ORDERLY },
        ].map((d) => ({ ...d, borderRadius: 3, barPercentage: 0.7, categoryPercentage: 0.7, maxBarThickness: 16 })),
      },
      options: {
        indexAxis: "y",
        maintainAspectRatio: false,
        animation: false,
        layout: { padding: { right: 24 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => [].concat(items[0].label)[0],
              label: (item) => `${item.dataset.label}: ${plural(item.raw, "order")}`,
            },
          },
        },
        scales: {
          x: {
            beginAtZero: true,
            suggestedMax: max + 0.5,
            ticks: { stepSize: 1, color: MUTED, font: { size: 12 } },
            grid: { color: GRID, drawTicks: false },
            border: { display: false },
          },
          y: {
            grid: { display: false },
            border: { display: false },
            ticks: {
              color: "#111",
              font: { size: 13 },
              padding: 12,
            },
          },
        },
      },
      plugins: [correctLine, barValues(rows)],
    });
  }

  // ---- Run demo ------------------------------------------------------------------

  function renderTimeline(entries, waiting) {
    const list = el("ol", { class: "timeline" }, entries.map((t) => {
      const isCheck = /^(Notification check|Check) \d+ of \d+/.test(t.state);
      return el("li", isCheck ? { class: "check" } : {}, [
        el("span", { class: "timeline-state" }, t.state),
        el("span", { class: "timeline-time" }, time(t.at)),
        ...(t.evidence ? [el("div", { class: "timeline-evidence" },
          Object.entries(t.evidence).map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n"))] : []),
      ]);
    }));
    if (waiting) list.append(el("li", { class: "check" }, el("p", { class: "timeline-waiting" }, waiting)));
    return list;
  }

  function initRunPage(data) {
    const select = document.getElementById("scenario");
    const description = document.getElementById("scenario-description");
    const notice = document.getElementById("notice");
    const resetButton = document.getElementById("reset");
    const buttons = {
      naive: document.getElementById("run-naive"),
      orderly: document.getElementById("run-orderly"),
    };
    const panels = {
      naive: document.getElementById("result-naive"),
      orderly: document.getElementById("result-orderly"),
    };
    const checkInputs = {
      checks: document.getElementById("check-count"),
      first_delay_s: document.getElementById("check-first"),
      factor: document.getElementById("check-factor"),
    };
    const schedule = document.getElementById("check-schedule");
    const runs = {}; // "scenario/agent" -> latest result
    for (const r of data.runs) runs[`${r.scenario}/${r.agent}`] = r;
    const scenarios = Object.fromEntries(data.scenarios.map((s) => [s.key, s]));
    let live = null; // { agent, scenario, status } while a run is in progress
    let batch = false; // true during "Run all scenarios"
    let othersBusy = null; // "A run is in progress: …" when another visitor is running something
    const busyNote = document.getElementById("busy-note");
    const runAllButton = document.getElementById("run-all");
    const runAllProgress = document.getElementById("run-all-progress");

    function say(text, isError) {
      notice.hidden = !text;
      notice.textContent = text || "";
      notice.classList.toggle("error", !!isError);
    }

    function checkPolicy() {
      return {
        checks: Number(checkInputs.checks.value),
        first_delay_s: Number(checkInputs.first_delay_s.value),
        factor: Number(checkInputs.factor.value),
      };
    }

    function showSchedule() {
      const p = checkPolicy();
      if (!(p.checks >= 1 && p.checks <= 10 && p.first_delay_s >= 0 && p.factor >= 1)) {
        schedule.textContent = "1–10 checks, wait ≥ 0 s, backoff ≥ 1";
        return;
      }
      const waits = Array.from({ length: p.checks }, (_, i) => +(p.first_delay_s * p.factor ** i).toFixed(3));
      const total = +waits.reduce((a, b) => a + b, 0).toFixed(3);
      schedule.textContent = `Waits ${waits.map((w) => `${w}s`).join(", ")} (${total}s in all)`;
    }

    function renderPanel(agent) {
      const key = select.value;
      const avail = data.availability[key][agent];
      const panel = panels[agent];
      panel.replaceChildren(el("div", { class: "result-agent" }, avail.label));

      if (live && live.agent === agent && live.scenario === key) {
        const st = live.status;
        panel.append(
          el("div", { class: "result-number running" }, "Running…"),
          el("p", { class: "result-meta" }, "Live from the ledger"),
          renderTimeline(st ? st.timeline : [], st ? st.waiting : null),
        );
        return;
      }
      const run = runs[`${key}/${agent}`];
      if (!run) {
        const text = avail.ready
          ? [el("p", { class: "empty-title" }, "Not run yet."),
             el("p", { class: "empty-text" }, `Click “${buttons[agent].textContent}” to place the order.`)]
          : [el("p", { class: "empty-title" }, "Not built yet."),
             el("p", { class: "empty-text" }, `This arrives in build phase ${avail.phase}.`)];
        panel.append(el("div", { class: "empty" }, text));
        return;
      }
      panel.append(
        el("div", { class: `result-number ${agent}` }, plural(run.orders_created, "order")),
        el("p", { class: "result-meta" },
          `${plural(run.notifications_sent, "notification")} sent · ran ${time(run.ran_at)}`),
      );
      if (run.outcome === "needs_human") {
        panel.append(el("p", { class: "result-flag" },
          "Too close to call, so it stopped and asked a person. No notification was sent."));
      }
      if (run.timeline.length) panel.append(renderTimeline(run.timeline, null));
    }

    function refresh() {
      const key = select.value;
      description.textContent = scenarios[key].description;
      const busy = !!live || batch || !!othersBusy;
      busyNote.hidden = !othersBusy;
      busyNote.textContent = othersBusy || "";
      for (const agent of ["naive", "orderly"]) {
        const avail = data.availability[key][agent];
        buttons[agent].disabled = !avail.ready || busy;
        buttons[agent].title = avail.ready ? "" : `Arrives in build phase ${avail.phase}`;
        renderPanel(agent);
      }
      resetButton.disabled = busy;
      select.disabled = busy;
      runAllButton.disabled = busy;
    }

    async function request(method, url, body) {
      const resp = await fetch(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: body ? JSON.stringify(body) : undefined,
      });
      const payload = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const detail = Array.isArray(payload.detail)
          ? payload.detail.map((d) => d.msg).join("; ")
          : payload.detail;
        throw new Error(detail || `Request failed (${resp.status})`);
      }
      return payload;
    }

    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    // Returns true if the run finished.
    async function runLive(agent) {
      const scenario = select.value;
      const body = { scenario, agent };
      if (agent === "orderly") body.checks = checkPolicy();
      say("");
      live = { agent, scenario, status: null };
      refresh();
      try {
        let status = await request("POST", "/api/run/start", body);
        while (status.status === "running") {
          live.status = status;
          renderPanel(agent);
          await sleep(300);
          status = await request("GET", `/api/run/${status.run_id}`);
        }
        if (status.status === "error") throw new Error(status.error);
        runs[`${scenario}/${agent}`] = status.result;
        return true;
      } catch (err) {
        say(err.message, true);
        return false;
      } finally {
        live = null;
        refresh();
      }
    }

    // Every scenario, naive then Orderly, run by the server in one go (it holds the run
    // lock throughout, so no one else's run lands in between). The look-alike goes last.
    async function runAll() {
      batch = true;
      say("");
      runAllProgress.hidden = false;
      runAllProgress.textContent = "Run all · starting…";
      refresh();
      try {
        let st = await request("POST", "/api/run-all/start", { checks: checkPolicy() });
        for (;;) {
          for (const r of st.results) runs[`${r.scenario}/${r.agent}`] = r;
          if (st.status !== "running") break;
          const cur = st.current;
          if (cur) {
            select.value = cur.scenario;
            live = cur.status === "running" ? { agent: cur.agent, scenario: cur.scenario, status: cur } : null;
            runAllProgress.textContent =
              `Run all · ${st.step} of ${st.total} · ${scenarios[cur.scenario].label} · ${data.availability[cur.scenario][cur.agent].label}`;
          }
          refresh();
          await sleep(300);
          st = await request("GET", `/api/run-all/${st.batch_id}`);
        }
        live = null;
        if (st.status === "error") {
          runAllProgress.textContent = "Run all stopped.";
          say(st.error, true);
          return;
        }
        runAllProgress.replaceChildren(`Done: ${plural(st.total, "run")}.`);
        if (st.needs_person) {
          runAllProgress.append(` ${st.needs_person} order${st.needs_person === 1 ? " needs" : "s need"} a person: `,
            el("a", { href: "/review" }, "open Review"), ".");
        }
      } catch (err) {
        runAllProgress.hidden = true;
        say(err.message, true);
      } finally {
        batch = false;
        live = null;
        refresh();
      }
    }

    // Is another visitor running something? Checked while this page is idle.
    async function checkBusy() {
      if (live || batch) return;
      try {
        const b = await request("GET", "/api/busy");
        const was = othersBusy;
        othersBusy = b.busy ? b.message : null;
        if (was && !othersBusy) {
          // Their run just finished: show its results here too.
          for (const r of (await request("GET", "/api/summary")).runs) runs[`${r.scenario}/${r.agent}`] = r;
        }
        if (was !== othersBusy) refresh();
      } catch {
        // A missed check is harmless; the next one comes in 2 s.
      }
    }
    setInterval(checkBusy, 2000);
    checkBusy();

    runAllButton.addEventListener("click", runAll);

    for (const [agent, button] of Object.entries(buttons)) {
      button.addEventListener("click", () => runLive(agent));
    }

    resetButton.addEventListener("click", async () => {
      say("Resetting…");
      try {
        say((await request("POST", "/api/reset")).message);
      } catch (err) {
        say(err.message, true);
      }
    });

    for (const input of Object.values(checkInputs)) input.addEventListener("input", showSchedule);
    select.addEventListener("change", () => { say(""); refresh(); });
    showSchedule();
    refresh();
  }

  // ---- Review ------------------------------------------------------------------------

  function initReviewPage() {
    const nameInput = document.getElementById("reviewer-name");
    const notice = document.getElementById("review-notice");
    const headline = document.getElementById("review-headline");
    const KEY = "orderly.reviewer";
    if (nameInput) nameInput.value = localStorage.getItem(KEY) || "";

    function say(text, isError) {
      notice.hidden = !text;
      notice.textContent = text || "";
      notice.classList.toggle("error", !!isError);
    }

    function updateCount() {
      const n = document.querySelectorAll(".review-card").length;
      headline.textContent = n
        ? `${n} order${n === 1 ? " needs" : "s need"} a person to decide.`
        : "Nothing needs a person right now.";
      document.getElementById("review-empty").hidden = n > 0;
      // Keep the name box while the confirmation message is showing; drop it with the last card.
      if (!n) nameInput.disabled = true;
    }

    document.querySelectorAll(".review-card").forEach((card) => {
      card.querySelectorAll("button[data-decision]").forEach((button) => {
        button.addEventListener("click", async () => {
          const name = nameInput.value.trim();
          if (!name) {
            say("Type your name first, so the ledger records who decided.", true);
            nameInput.focus();
            return;
          }
          localStorage.setItem(KEY, name);
          const body = { decision: button.dataset.decision, resolved_by: name };
          if (button.dataset.candidate) body.candidate = button.dataset.candidate;
          card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
          say("Working…");
          try {
            const resp = await fetch(`/api/review/${card.dataset.actionId}`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            const payload = await resp.json().catch(() => ({}));
            if (!resp.ok) {
              const detail = Array.isArray(payload.detail) ? payload.detail.map((d) => d.msg).join("; ") : payload.detail;
              throw new Error(detail || `Request failed (${resp.status})`);
            }
            card.remove();
            updateCount();
            say(`Decided by ${payload.resolved_by}. ${payload.message}`);
          } catch (err) {
            card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
            say(err.message, true);
          }
        });
      });
    });
  }

  window.Orderly = { renderOrdersChart, initRunPage, initReviewPage };
})();
