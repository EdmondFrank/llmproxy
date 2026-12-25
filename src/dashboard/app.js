"use strict";
const $ = (id) => document.getElementById(id),
  el = (tag, text) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    return n;
  };
const day = 86400000,
  iso = (t) => new Date(t).toISOString().slice(0, 10),
  num = (n) => Number(n ?? 0).toLocaleString("en-US"),
  money = (n) =>
    n == null
      ? "Unpriced"
      : n.toLocaleString("en-US", {
          style: "currency",
          currency: "USD",
          maximumFractionDigits: 6,
        });
let csrf = sessionStorage.getItem("csrf"),
  tab = "Overview",
  offset = 0,
  pending,
  sortKey = "",
  direction = 1,
  redraw = () => {};
const dimensions = ["model", "provider", "client"];
function theme(dark) {
  document.documentElement.classList.toggle("dark", dark);
  $("theme").textContent = dark ? "Light" : "Dark";
  redraw();
}
theme(
  (localStorage.theme ??
    (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")) ===
    "dark",
);
$("theme").onclick = () => {
  localStorage.theme = $("theme").textContent.toLowerCase();
  theme(localStorage.theme === "dark");
};
function resetSession() {
  sessionStorage.removeItem("csrf");
  location.replace("/dashboard");
}
async function api(path, options = {}) {
  const res = await fetch("/api/" + path, {
    ...options,
    headers: { "X-LLM-Dashboard": csrf },
    cache: "no-store",
  });
  if (res.status === 401) resetSession();
  if (!res.ok)
    throw Error(
      res.status === 413
        ? "Narrow the filter range."
        : `Unable to load ${path.split("?")[0]} (${res.status})`,
    );
  return res;
}
$("login").onsubmit = async (e) => {
  e.preventDefault();
  const body = $("password").value;
  $("password").value = "";
  try {
    const r = await fetch("/api/login", {
      method: "POST",
      headers: { "X-LLM-Dashboard": "login" },
      body,
    });
    if (!r.ok) throw Error();
    csrf = (await r.json()).session;
    sessionStorage.setItem("csrf", csrf);
    refresh();
  } catch {
    $("loginerror").textContent =
      "Sign-in failed. Check the token or try again in a minute.";
  }
};
$("logout").onclick = async () => {
  pending?.abort();
  try {
    await api("logout", { method: "POST" });
    resetSession();
  } catch {
    $("error").textContent = "Sign-out failed. Retry.";
  }
};
function dates() {
  const r = $("range").value;
  if (r === "custom") return;
  const end = Date.parse(iso(Date.now())) - (r === "yesterday" ? day : 0);
  $("end").value = r === "all" ? "" : iso(end);
  $("start").value = r === "all" ? "" : iso(end - ((Number(r) || 1) - 1) * day);
}
function filters() {
  return Object.fromEntries(
    ["start", "end", "source", ...dimensions].map((k) => [k, $(k).value]),
  );
}
function cards(s, old) {
  const delta = (k) =>
    old?.[k]
      ? `${((s[k] / old[k] - 1) * 100).toFixed(1)}% vs prior period`
      : "";
  $("cards").replaceChildren(
    ...[
      ["Tokens", num(s.tokens), delta("tokens")],
      ["Requests", num(s.requests), delta("requests")],
      ["Input", num(s.input), delta("input")],
      ["Output", num(s.output), delta("output")],
      [
        "Estimated cost",
        money(s.cost),
        `${num(s.priced)} of ${num(s.requests)} priced`,
      ],
      ["Models", num(s.models), `${num(s.clients)} native clients`],
      [
        "Tokens / request",
        s.requests ? num(Math.round(s.tokens / s.requests)) : "—",
        "",
      ],
      ["Native requests", num(s.requests - s.legacy), `${num(s.legacy)} ExHub`],
    ].map(([label, value, detail]) => {
      const n = el("div");
      n.className = "card";
      n.append(el("small", label), el("strong", value), el("span", detail));
      return n;
    }),
  );
}
function draw(id, rows) {
  const box = $(id);
  box.replaceChildren();
  if (!rows.length) {
    box.textContent = "No activity";
    return;
  }
  const heat = id === "heat",
    canvas = el("canvas"),
    tip = el("output"),
    w = Math.max(200, box.clientWidth),
    h = heat ? 125 : 230,
    scale = devicePixelRatio || 1;
  box.append(canvas, tip);
  canvas.width = w * scale;
  canvas.height = h * scale;
  canvas.style.height = h + "px";
  const c = canvas.getContext("2d");
  c.scale(scale, scale);
  const ink = getComputedStyle(box).color;
  const peak = Math.max(
    1,
    ...rows.map((r) => (heat ? r.tokens : r.input + r.output)),
  );
  let hit;
  if (heat) {
    const start = Date.parse(rows[0].label),
      weeks = Math.ceil(
        ((Date.parse(rows.at(-1).label) - start) / day + 1) / 7,
      ),
      width = w / weeks,
      lookup = new Map();
    for (const r of rows) {
      const i = (Date.parse(r.label) - start) / day;
      lookup.set(i, r);
      c.fillStyle = `rgba(13,160,145,${0.2 + 0.8 * Math.sqrt(r.tokens / peak)})`;
      c.fillRect(
        Math.floor(i / 7) * width,
        (i % 7) * 15,
        Math.max(1, width - 1),
        13,
      );
    }
    hit = (x, y) =>
      y < 105 && lookup.get(Math.floor(x / width) * 7 + Math.floor(y / 15));
  } else {
    const width = w / rows.length;
    rows.forEach((r, i) => {
      let y = h - 25;
      for (const [key, color] of [
        ["input", "#0b998b"],
        ["output", "#9071ea"],
      ]) {
        const v = (r[key] / peak) * (h - 50);
        y -= v;
        c.fillStyle = color;
        c.fillRect(i * width, y, Math.max(1, width * 0.85), v);
      }
    });
    hit = (x) => rows[Math.floor(x / width)];
    c.fillStyle = ink;
    c.fillText("Peak " + num(peak), 0, 12);
  }
  c.fillStyle = ink;
  c.fillText(rows[0].label, 0, h - 4);
  c.textAlign = "right";
  c.fillText(rows.at(-1).label, w, h - 4);
  canvas.onpointermove = (e) => {
    const r = hit(
      (e.offsetX * w) / canvas.clientWidth,
      (e.offsetY * h) / canvas.clientHeight,
    );
    tip.textContent = r
      ? `${r.label} · ${num(r.input)} input · ${num(r.output)} output`
      : "";
  };
  canvas.onpointerleave = () => (tip.textContent = "");
}
window.onresize = () => redraw();
function table(data) {
  const keys = Object.keys(data[0] ?? {});
  $("columns").replaceChildren();
  $("rows").replaceChildren();
  const tr = el("tr");
  $("columns").append(tr);
  if (!keys) {
    const empty = el("tr");
    empty.append(el("td", "No records"));
    $("rows").append(empty);
    return;
  }
  for (const k of keys) {
    const th = el("th"),
      btn = el(
        "button",
        k + (sortKey === k ? (direction === 1 ? " ↑" : " ↓") : ""),
      );
    btn.onclick = () => {
      direction = k === sortKey ? -direction : 1;
      sortKey = k;
      table(data);
    };
    th.append(btn);
    tr.append(th);
  }
  if (sortKey)
    data = data
      .slice()
      .sort(
        (a, b) =>
          direction *
          (typeof a[sortKey] === "string"
            ? a[sortKey].localeCompare(b[sortKey])
            : a[sortKey] - b[sortKey]),
      );
  for (const row of data) {
    const tr = el("tr");
    for (const k of keys) {
      const v = row[k];
      tr.append(
        el(
          "td",
          ["cost", "cost_usd"].includes(k)
            ? money(v)
            : ["ts", "checked"].includes(k)
              ? new Date(v * 1000).toISOString()
              : ["status", "upstream_status"].includes(k)
                ? v || "—"
                : typeof v === "number"
                  ? num(v)
                  : (v ?? "—"),
        ),
      );
    }
    $("rows").append(tr);
  }
}
async function refresh() {
  if (!csrf) return;
  pending?.abort();
  pending = new AbortController();
  const { signal } = pending;
  dates();
  const f = filters();
  $("error").textContent = "";
  $("updated").textContent = "Updating…";
  const get = async (route, args = f) =>
    (
      await api(
        (route.includes("/") ? route : "usage/" + route) +
          "?" +
          new URLSearchParams(args),
        { signal },
      )
    ).json();
  try {
    if (
      $("range").value === "custom" &&
      (!f.start || !f.end || f.start > f.end)
    )
      throw Error("Select a valid UTC interval.");
    const a = Date.parse(f.start),
      b = Date.parse(f.end),
      prior =
        a > 0
          ? get("summary", {
              ...f,
              start: iso(a - (b - a) - day),
              end: iso(a - day),
            })
          : [];
    const [summary, old, ...groups] = await Promise.all([
      get("summary"),
      prior,
      ...dimensions.map((k) => get(k + "s", { ...f, [k]: "" })),
    ]);
    signal.throwIfAborted();
    $("login").hidden = true;
    $("app").hidden = $("logout").hidden = false;
    cards(summary[0], old[0]);
    dimensions.forEach((k, i) => {
      const names = new Set(groups[i].map((r) => r.label));
      if (f[k]) names.add(f[k]);
      $(k).replaceChildren(
        new Option("All", ""),
        ...[...names].sort().map((x) => new Option(x, x)),
      );
      $(k).value = f[k];
    });
    const overview = tab === "Overview";
    $("logfilters").hidden = tab !== "Logs";
    $("details").hidden = overview;
    $("overview").hidden = !overview;
    redraw = () => {};
    if (overview) {
      const [trend, heat] = await Promise.all([
        get("trends", { ...f, unit: $("unit").value }),
        get("heatmap"),
      ]);
      signal.throwIfAborted();
      redraw = () => {
        draw("chart", trend);
        draw("heat", heat);
      };
      redraw();
      const models = f.model ? await get("models") : groups[0];
      signal.throwIfAborted();
      $("ranking").replaceChildren(
        ...models.slice(0, 6).map((r) => {
          const label = el("label", `${r.label} · ${num(r.tokens)}`),
            bar = el("progress");
          bar.max = models[0].tokens || 1;
          bar.value = r.tokens;
          label.append(bar);
          return label;
        }),
      );
    } else {
      let data,
        caption = "";
      if (tab === "Logs") {
        caption =
          "Native access · newest 2,000 lines or 1 MiB · newest first · filters apply to this window, not summary cards";
        data =
          f.source === "exhub"
            ? []
            : await get("logs", {
                ...f,
                offset,
                ...Object.fromEntries(
                  logFields.map((k) => [k, $(k).value.trim()]),
                ),
              }).catch((e) => {
                if (e.message.endsWith("(404)")) {
                  caption =
                    "Access logging is disabled. Enable access_log on both services.";
                  return [];
                }
                throw e;
              });
      } else if (tab === "Migration") {
        data = await get("migration/status", {});
        caption = "Latest imports and sync checks · all dates, UTC";
      } else if (tab === "System") {
        const status = await get("system/status", {});
        data = Object.entries(status).map(([metric, value]) => ({
          metric,
          value: JSON.stringify(value),
        }));
        caption = "Live gateway status · independent of usage filters";
      } else if (tab === "Costs") {
        data = (await get("providers")).map(
          ({ label, cost, priced, requests }) => ({
            provider: label,
            cost,
            priced,
            unpriced: requests - priced,
          }),
        );
        caption = "Only priced requests contribute to totals.";
      } else if (tab === "Requests") {
        data = await get("requests", { ...f, offset });
        caption = "Native only · sort within page";
      } else data = await get(tab.toLowerCase());
      signal.throwIfAborted();
      $("heading").textContent = tab;
      $("caption").textContent = caption;
      $("pages").hidden = tab !== "Requests" && tab !== "Logs";
      $("page").textContent = offset / 50 + 1;
      $("prev").disabled = !offset;
      $("next").disabled =
        tab === "Logs"
          ? data.length <= 50
          : offset + 50 >= summary[0].requests - summary[0].legacy;
      table(tab === "Logs" ? data.slice(0, 50) : data);
    }
    $("updated").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (e) {
    if (!signal.aborted) {
      $("error").textContent = $("loginerror").textContent = e.message;
      $("updated").textContent = "Not current";
    }
  }
}
for (const name of [
  "Overview",
  "Models",
  "Providers",
  "Clients",
  "Requests",
  "Logs",
  "Costs",
  "System",
  "Migration",
]) {
  const btn = el("button", name);
  btn.classList.toggle("active", name === tab);
  btn.onclick = () => {
    tab = name;
    offset = 0;
    sortKey = "";
    for (const n of $("nav").children) n.classList.toggle("active", n === btn);
    refresh();
  };
  $("nav").append(btn);
}
const logFields = ["outcome", "status", "request_id"];
for (const v of [
  "completed",
  "limited",
  "rejected",
  "upstream_error",
  "cancelled",
  "interrupted",
  "timeout",
  "transport_error",
  "connect_error",
  "dns_error",
  "tls_error",
])
  $("outcome").add(new Option(v, v));
$("logfilters").onchange = () => {
  offset = 0;
  refresh();
};
$("filters").onchange = (e) => {
  if (["start", "end"].includes(e.target.id)) $("range").value = "custom";
  offset = 0;
  refresh();
};
$("reset").onclick = () => {
  for (const k of [...dimensions, ...logFields, "source"]) $(k).value = "";
  $("range").value = "30";
  offset = 0;
  refresh();
};
$("unit").onchange = $("refresh").onclick = refresh;
$("prev").onclick = () => {
  offset -= 50;
  refresh();
};
$("next").onclick = () => {
  offset += 50;
  refresh();
};
for (const format of ["csv", "json"])
  $(format).onclick = async () => {
    try {
      const r = await api(
          "usage/export?" + new URLSearchParams({ ...filters(), format }),
        ),
        link = el("a");
      link.href = URL.createObjectURL(await r.blob());
      link.download = "usage." + format;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    } catch (e) {
      $("error").textContent = e.message;
    }
  };
refresh();
setInterval(() => {
  if (!document.hidden) refresh();
}, 60000);
