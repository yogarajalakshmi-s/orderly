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

  function renderOrdersChart(canvasId, rows) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || typeof Chart === "undefined") return;
    const max = Math.max(2, ...rows.flatMap((r) => [r.naive || 0, r.orderly || 0]));
    new Chart(canvas, {
      type: "bar",
      data: {
        labels: rows.map((r) => (r.note ? [r.label, r.note] : r.label)),
        datasets: [
          { label: "Naive agent", data: rows.map((r) => r.naive), backgroundColor: NAIVE },
          { label: "Orderly", data: rows.map((r) => r.orderly), backgroundColor: ORDERLY },
        ].map((d) => ({ ...d, borderRadius: 3, barPercentage: 0.7, categoryPercentage: 0.7, maxBarThickness: 16 })),
      },
      options: {
        indexAxis: "y",
        maintainAspectRatio: false,
        animation: false,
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
      plugins: [correctLine],
    });
  }

  // ---- Run demo ------------------------------------------------------------------

  function initRunPage(data) {
    const select = document.getElementById("scenario");
    const description = document.getElementById("scenario-description");
    const notice = document.getElementById("notice");
    const buttons = {
      naive: document.getElementById("run-naive"),
      orderly: document.getElementById("run-orderly"),
    };
    const panels = {
      naive: document.getElementById("result-naive"),
      orderly: document.getElementById("result-orderly"),
    };
    const runs = {}; // "scenario/agent" -> latest result
    for (const r of data.runs) runs[`${r.scenario}/${r.agent}`] = r;
    const scenarios = Object.fromEntries(data.scenarios.map((s) => [s.key, s]));

    function say(text, isError) {
      notice.hidden = !text;
      notice.textContent = text || "";
      notice.classList.toggle("error", !!isError);
    }

    function renderPanel(agent) {
      const key = select.value;
      const avail = data.availability[key][agent];
      const run = runs[`${key}/${agent}`];
      const panel = panels[agent];
      panel.replaceChildren();
      panel.append(el("div", { class: "result-agent" }, avail.label));
      if (!run) {
        const text = avail.ready
          ? [el("p", { class: "empty-title" }, "Not run yet."),
             el("p", { class: "empty-text" }, `Click “${buttons[agent].textContent}” to place the order.`)]
          : [el("p", { class: "empty-title" }, "Not built yet."),
             el("p", { class: "empty-text" }, `The ${avail.label === "Orderly" ? "Orderly engine" : "naive agent"} for this scenario arrives in build phase ${avail.phase}.`)];
        panel.append(el("div", { class: "empty" }, text));
        return;
      }
      panel.append(
        el("div", { class: `result-number ${agent}` }, plural(run.orders_created, "order")),
        el("p", { class: "result-meta" },
          `${plural(run.notifications_sent, "notification")} sent · ran ${time(run.ran_at)}`),
      );
      if (run.timeline.length) {
        panel.append(el("ol", { class: "timeline" }, run.timeline.map((t) =>
          el("li", {}, [
            el("span", { class: "timeline-state" }, t.state),
            el("span", { class: "timeline-time" }, time(t.at)),
            ...(t.evidence ? [el("div", { class: "timeline-evidence" },
              Object.entries(t.evidence).map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n"))] : []),
          ]),
        )));
      }
    }

    function refresh() {
      const key = select.value;
      description.textContent = scenarios[key].description;
      for (const agent of ["naive", "orderly"]) {
        const avail = data.availability[key][agent];
        buttons[agent].disabled = !avail.ready;
        buttons[agent].title = avail.ready ? "" : `Arrives in build phase ${avail.phase}`;
        renderPanel(agent);
      }
    }

    async function post(url, body) {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: body ? JSON.stringify(body) : undefined,
      });
      const payload = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(payload.detail || `Request failed (${resp.status})`);
      return payload;
    }

    for (const [agent, button] of Object.entries(buttons)) {
      button.addEventListener("click", async () => {
        button.disabled = true;
        say("Running…");
        try {
          const result = await post("/api/run", { scenario: select.value, agent });
          runs[`${result.scenario}/${result.agent}`] = result;
          say("");
        } catch (err) {
          say(err.message, true);
        }
        refresh();
      });
    }

    document.getElementById("reset").addEventListener("click", async () => {
      say("Resetting…");
      try {
        say((await post("/api/reset")).message);
      } catch (err) {
        say(err.message, true);
      }
    });

    select.addEventListener("change", () => { say(""); refresh(); });
    refresh();
  }

  window.Orderly = { renderOrdersChart, initRunPage };
})();
