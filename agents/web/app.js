const $ = (id) => document.getElementById(id);
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
const labels = {
  complete: "Ukończono",
  tested: "Gotowe",
  running: "W toku",
  prepared: "Przygotowano",
  testing: "Testy",
  failed: "Błąd",
  stopped: "Zatrzymano",
  waiting: "Oczekuje",
  released: "Zwolniono",
  starting: "Uruchamianie",
  paused: "Pauza",
  pausing: "Wstrzymywanie",
  stopping: "Zatrzymywanie",
  interrupted: "Przerwano",
};
const status = (s) =>
  '<span class="status ' + esc(s) + '">' + esc(labels[s] || s) + "</span>";
const colors = ["#ab9bff", "#7ad9e3", "#ffbd7d", "#c1ef80", "#ffa9d4"];
const pad = (n) => String(n).padStart(2, "0");
const money = (v) => (v == null ? "—" : "$" + v.toFixed(3));
const duration = (n) =>
  n == null
    ? "—"
    : (n >= 60 ? Math.floor(n / 60) + " min " : "") +
      (n % 60).toFixed(1) +
      " s";
const icons = [
  "M9 5h12M9 12h12M9 19h12M2 5l1 1 2-3M2 12l1 1 2-3M2 19l1 1 2-3",
  "M9 3h6M12 3v4M3 8h18v12H3zM8 13v2M16 13v2",
  "M12 7v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
  "M12 2v20M17 6H9a3 3 0 0 0 0 6h6a3 3 0 0 1 0 6H6",
];
let data,
  run,
  plan = [],
  chosen = "",
  selected = "",
  tab = "diff",
  zoom = 0,
  patchKey = "",
  action = "",
  busy = false,
  seq = 0,
  signature = "";
const task = (t) => run.tasks?.[t.id] || { state: "waiting" };
const active = (t) =>
  ["running", "testing", "prepared"].includes(task(t).state);
function flash(message) {
  $("alert").textContent = message || "";
  $("alert").hidden = !message;
}
let projectName = new URLSearchParams(location.search).get("project");
async function request(url, opts = {}) {
  if (projectName) opts.headers = {...opts.headers, "X-Scion-Project": projectName};
  const res = await fetch(url, opts),
    json = await res.json();
  if (!res.ok) throw Error(json.error || "Błąd połączenia");
  return json;
}
function metrics() {
  const count = plan.filter((t) => task(t).state === "tested").length;
  const live = plan.filter((t) => task(t).state === "running").length;
  const seconds = run.started_at
    ? (run.finished_at || Date.now() / 1000) - run.started_at
    : null;
  const items = [
    ["Ukończone zadania", count + " / " + plan.length, ""],
    ["Aktywni agenci", live, "limit " + data.jobs],
    [
      "Czas przebiegu",
      duration(seconds == null ? null : Math.max(0, seconds)),
      "",
    ],
    [
      "Zgłoszony koszt",
      data.demo ? "$0.00" : money(run.reported_cost_usd),
      data.demo
        ? "lokalnie"
        : (run.workers_reporting_cost || 0) + " / " + plan.length + " raportów",
    ],
  ];
  $("metrics").innerHTML = items
    .map(
      ([name, value, caption], i) =>
        '<div class="metric"><div><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="1.8"><path d="' +
        icons[i] +
        '"/></svg>' +
        name +
        "</div><b>" +
        value +
        "</b><small>" +
        caption +
        "</small>" +
        (!i
          ? '<div class="meter"><div style="width:' +
            (100 * count) / plan.length +
            '%"></div></div>'
          : "") +
        "</div>",
    )
    .join("");
}
function graph() {
  if (!data || !plan.length) return;
  const columns = [],
    pos = new Map(),
    v = $("viewport"),
    c = $("canvas");
  for (const t of plan) {
    const level = Math.max(
      0,
      ...(t.depends_on || []).map((d) => pos.get(d).level + 1),
    );
    const col = (columns[level] ??= []);
    pos.set(t.id, { level, row: col.length });
    col.push(t);
  }
  const w = 185,
    h = 88,
    gap = 47,
    step = 134;
  const W = columns.length * (w + gap) - gap + 40,
    H = Math.max(...columns.map((c) => c.length), 1) * step + 20;
  const scale =
    zoom ||
    Math.min(
      1.12,
      Math.max(0.78, Math.min(v.clientWidth / W, v.clientHeight / H)),
    );
  const width = Math.max(W * scale, v.clientWidth),
    height = Math.max(H * scale, v.clientHeight);
  c.style.width = width + "px";
  c.style.height = height + "px";
  $("fit").textContent = Math.round(scale * 100) + "%";
  let edges = "",
    nodes = "";
  plan.forEach((t, i) => {
    const p = pos.get(t.id),
      s = task(t).state;
    p.x = (width - W * scale) / 2 + (20 + p.level * (w + gap)) * scale;
    p.y =
      height / 2 +
      (step * (p.row - (columns[p.level].length - 1) / 2) - h / 2) * scale;
    for (const d of t.depends_on || []) {
      const source = pos.get(d),
        x = source.x + w * scale,
        y = source.y + (h * scale) / 2,
        yy = p.y + (h * scale) / 2,
        mid = (p.x + x) / 2;
      const color = t.id === selected || d === selected ? "#a1cf80" : "#495765";
      edges +=
        '<path d="M' +
        x +
        " " +
        y +
        " C " +
        mid +
        " " +
        y +
        ", " +
        mid +
        " " +
        yy +
        ", " +
        p.x +
        " " +
        yy +
        '" fill="none" stroke="' +
        color +
        '" stroke-width="1.7"/><circle cx="' +
        x +
        '" cy="' +
        y +
        '" r="3" fill="' +
        color +
        '"/><circle cx="' +
        p.x +
        '" cy="' +
        yy +
        '" r="3" fill="' +
        color +
        '"/>';
    }
    nodes +=
      '<button class="node ' +
      esc(s) +
      (t.id === selected ? " active" : "") +
      '" data-key="' +
      esc(t.id) +
      '" title="' +
      esc(t.title + " · " + labels[s]) +
      '" style="left:' +
      p.x +
      "px;top:" +
      p.y +
      "px;transform:scale(" +
      scale +
      ')"><span class="row">T-' +
      pad(i + 1) +
      '<span class="tick">' +
      (s === "tested" ? "✓" : s === "failed" ? "!" : active(t) ? "●" : "") +
      "</span></span><strong>" +
      esc(t.title) +
      "</strong><small>" +
      esc(t.worker) +
      "</small></button>";
  });
  c.innerHTML =
    '<svg width="' +
    width +
    '" height="' +
    height +
    '">' +
    edges +
    "</svg>" +
    nodes;
}
function roster() {
  const groups = new Map();
  for (const t of plan) {
    if (!groups.has(t.worker)) groups.set(t.worker, []);
    groups.get(t.worker).push(t);
  }
  $("count").textContent = groups.size;
  $("agents").innerHTML = [...groups]
    .map(([name, tasks], i) => {
      const state = [
        "failed",
        "running",
        "testing",
        "prepared",
        "waiting",
        "released",
        "tested",
      ].find((s) => tasks.some((t) => task(t).state === s));
      const sum = (fn) => {
        const values = tasks.map((t) => fn(task(t))).filter((v) => v != null);
        return values.length ? values.reduce((a, b) => a + b, 0) : null;
      };
      return (
        '<tr><td><span class="agent" style="color:' +
        colors[i % colors.length] +
        '">' +
        esc(name.slice(0, 2).toUpperCase()) +
        "</span>" +
        esc(name) +
        "</td><td>" +
        tasks
          .map(
            (t) =>
              '<button class="link" data-key="' +
              esc(t.id) +
              '">T-' +
              pad(plan.indexOf(t) + 1) +
              "</button>",
          )
          .join(" ") +
        "</td><td>" +
        status(state) +
        "</td><td>" +
        duration(sum((t) => t.worker_seconds)) +
        "</td><td>" +
        (sum((t) =>
          t.usage?.input_tokens == null
            ? null
            : t.usage.input_tokens + (t.usage.output_tokens || 0),
        ) ?? "—") +
        "</td><td>" +
        (data.demo ? "$0.00" : money(sum((t) => t.usage?.cost_usd))) +
        "</td></tr>"
      );
    })
    .join("");
}
async function detail() {
  const t = plan.find((t) => t.id === selected);
  if (!t) return;
  const r = task(t),
    el = $("content");
  $("summary").innerHTML =
    '<div class="row"><span class="kicker">T-' +
    pad(plan.indexOf(t) + 1) +
    "　/　" +
    esc(t.worker) +
    '</span><div class="spacer"></div>' +
    status(r.state) +
    "</div><h2>" +
    esc(t.title) +
    "</h2>";
  for (const k of ["diff", "info"]) $(k).classList.toggle("on", tab === k);
  if (tab === "info") {
    patchKey = "";
    el.innerHTML =
      "<dl>" +
      Object.entries({
        Zadanie: t.title,
        Zakres: t.paths.join(", "),
        "Zależy od": (t.depends_on || []).join(", ") || "—",
        "Czas pracy": duration(r.worker_seconds),
        "Zaliczone kontrole": r.checks_passed ?? 0,
        Commit: r.commit || "—",
        Koszt: data.demo ? "$0.00" : money(r.usage?.cost_usd),
        Próby: r.attempts?.length || "—",
        "SHA-256": r.sha256 || "—",
        Błąd: r.error || "—",
      })
        .map(([k, v]) => "<dt>" + k + "</dt><dd>" + esc(v) + "</dd>")
        .join("") +
      "</dl>";
    return;
  }
  const key = [data.id, selected, r.sha256, r.state].join(":");
  if (key === patchKey) return;
  patchKey = key;
  el.scrollTop = 0;
  el.scrollLeft = 0;
  if (!r.sha256) {
    el.innerHTML =
      '<div class="note">' +
      esc(r.error || "Zmiany pojawią się po zakończeniu pracy agenta.") +
      "</div>";
    return;
  }
  el.textContent = "Wczytywanie…";
  try {
    const patch = await request(
      "/patch?" + new URLSearchParams({ id: data.id, task: selected }),
    );
    if (key !== patchKey) return;
    el.innerHTML =
      '<div class="file">' +
      esc(r.files.join(" · ")) +
      "</div>" +
      Object.entries(r.symbols || {}).map(([file, changes]) =>
        Object.entries(changes || {}).map(([fn, action]) =>
          '<div class="file">' + esc(file + " · " + fn + " · " +
            ({added: "dodano", removed: "usunięto", modified: "zmieniono"})[action]) + "</div>"
        ).join("")
      ).join("") + "<pre>" +
      patch.text
        .split("\n")
        .filter(
          (l) => !/^(index |diff --git |new file mode |--- |\+\+\+ )/.test(l),
        )
        .map(
          (l) =>
            '<span class="' +
            (l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "") +
            '">' +
            esc(l) +
            "</span>",
        )
        .join("") +
      "</pre>" +
      (patch.truncated
        ? '<div class="note">Podgląd ograniczony do 64 KiB</div>'
        : "");
  } catch (e) {
    if (key === patchKey) {
      patchKey = "";
      el.textContent = e.message;
    }
  }
}
async function updateMemory(payload) {
  if (busy) return;
  busy = true;
  try {
    await request("/control", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Scion": "control"},
      body: JSON.stringify(payload),
    });
    if (payload.action === "remember") $("noteText").value = "";
    if (payload.action === "discard") chosen = "";
  } catch (e) {
    window.alert(e.message);
  } finally {
    busy = false;
    signature = "";
    await refresh();
  }
}
$("noteForm").onsubmit = (event) => {
  event.preventDefault();
  const kind = $("noteKind").value;
  updateMemory({action: "remember", kind, text: $("noteText").value,
    source: kind === "lesson" ? data.id : null});
};
$("discard").onclick = () => {
  if (window.confirm("Odrzucić przygotowany plan? Ponowne planowanie może zużyć limit modelu."))
    updateMemory({action: "discard", approval: data.draft.id});
};
function renderMemory() {
  $("memory").hidden = !data.planner;
  if (!data.planner) return;
  const notes = data.memory || [];
  const locked = !!data.current || ["planning","ready"].includes(data.draft?.state);
  $("discard").hidden = data.draft?.state !== "ready";
  $("memoryCount").textContent = notes.length + " / 12";
  $("memoryStatus").textContent = locked ? "Pamięć jest zablokowana na czas planowania i pracy agentów."
    : data.id ? "Wnioski będą powiązane z przebiegiem " + data.id + "." : "";
  for (const field of $("noteForm").elements) field.disabled = locked || notes.length >= 12;
  $("notes").replaceChildren(...notes.map(note => {
    const row = document.createElement("article");
    const content = document.createElement("div");
    const label = document.createElement("small");
    label.textContent = (note.kind === "decision" ? "Decyzja" : "Wniosek")
      + (note.source ? " · " + note.source : "")
      + (run.memory_ids?.includes(note.id) ? " · użyto w tym przebiegu" : "");
    content.append(label, note.text);
    const remove = document.createElement("button");
    remove.textContent = "Usuń";
    remove.disabled = locked;
    remove.onclick = () => {
      if (window.confirm("Usunąć wpis z pamięci przyszłych misji?"))
        updateMemory({action: "forget", note: note.id});
    };
    row.append(content, remove);
    return row;
  }));
}
let simulation;
function renderSchedule() {
  const box = $("schedule");
  box.hidden = !data.scheduler || !plan.length;
  if (box.hidden) return;
  const preview = simulation && simulation.id === data.id;
  const routes = preview ? simulation.routing : data.id ? run.routing : data.draft.routing;
  $("simulate").hidden = !data.id;
  $("simulate").textContent = preview ? "Wróć do historii" : "Symuluj przydział";
  $("routeHint").textContent = preview
    ? "Symulacja według bieżących ustawień. Bez uruchamiania modeli i zmiany historii."
    : !data.id ? "Przydział do zatwierdzenia. Po akceptacji modele pozostaną bez zmian."
    : Object.keys(routes || {}).length ? "Przydział zatwierdzony dla tego przebiegu."
    : "Brak zapisanych decyzji. Symulacja nie wywołuje modeli.";
  const kinds = {docs:"Dokumentacja",tests:"Testy",code:"Kod",complex:"Złożone"};
  $("routes").replaceChildren(...plan.flatMap(t => {
    const r = routes?.[t.id];
    if (!r?.model) return [];
    const row = document.createElement("article");
    const label = document.createElement("strong");
    label.textContent = t.id;
    const model = document.createElement("code");
    model.textContent = r.model;
    const explanation = document.createElement("span");
    const basis = r.cost_basis === "usd" ? "mediana " + money(r.usd) : "klasa kosztu " + r.tier + "/3";
    const history = r.samples ? (r.samples - r.failures) + "/" + r.samples + " udanych" : "brak historii";
    explanation.textContent = [kinds[r.kind], r.worker, basis, history,
      r.seconds != null ? duration(r.seconds) : ""].filter(Boolean).join(" · ");
    const alternatives = Object.values(r.alternatives || {});
    if (alternatives.length) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "Porównaj oceny";
      details.append(summary, "Niższa ocena wygrywa. " +
        [r, ...alternatives].map(c => c.model + " · " + c.score).join(" / "));
      explanation.append(details);
    }
    row.append(label, model, explanation);
    return [row];
  }));
}
$("simulate").onclick = async () => {
  const id = data.id;
  $("simulate").disabled = true;
  try {
    if (simulation?.id === id) simulation = null;
    else {
      const result = await request("/control", {
        method:"POST", headers:{"Content-Type":"application/json","X-Scion":"control"},
        body: JSON.stringify({action:"simulate",id}),
      });
      if (data.id === id) simulation = {id, routing:result.routing};
    }
    renderSchedule();
  } catch (e) {
    window.alert(e.message);
  } finally {
    $("simulate").disabled = false;
  }
};
function render(next) {
  const changed = next.id !== data?.id || next.draft?.id !== data?.draft?.id;
  data = next;
  run = data.run || { state: "waiting" };
  plan = data.plan;
  renderMemory();
  if (changed) simulation = null;
  renderSchedule();
  if (
    plan.length &&
    (changed || !selected || !plan.some((t) => t.id === selected))
  ) {
    selected = (
      plan.find((t) => task(t).state === "failed") ||
      plan.find(active) ||
      (innerWidth > 700 && plan.find((t) => t.id === "total")) ||
      plan[0]
    ).id;
    zoom = 0;
    tab = "diff";
    patchKey = "";
    $("viewport").scrollLeft = 0;
  }
  const mode = data.control;
  if (data.projects && $("projects").hidden) {
    projectName = data.project;
    const select = $("projects");
    select.replaceChildren(...data.projects.map(name => new Option(name, name)));
    select.value = projectName;
    select.hidden = data.projects.length < 2;
    select.onchange = () => location.search = new URLSearchParams({project: select.value});
  }
  $("mode").textContent = data.demo ? "DEMO" : "GIT";
  $("title").textContent = data.demo ? "Koszyk i dostawa" : data.repo;
  $("project").textContent =
    (data.demo ? "Projekt demonstracyjny" : "Projekt") + "   /   " + data.repo;
  $("history").innerHTML = data.ids
    .map(
      (k) =>
        '<option value="' +
        esc(k) +
        '">' +
        k.slice(10, 12) +
        "." +
        k.slice(8, 10) +
        " · " +
        k.slice(13, 15) +
        ":" +
        k.slice(15, 17) +
        ":" +
        k.slice(17, 19) +
        " · " +
        k.slice(-6) +
        "</option>",
    )
    .join("");
  $("history").hidden = !data.ids.length;
  $("history").value = data.id || "";

  const draft = data.draft || {};
  const reviewing = data.planner && !data.id && draft.state === "ready";
  $("recover").hidden = !(data.planner && !data.current && run.policy &&
    ["failed", "stopped", "interrupted"].includes(run.state) &&
    !["planning", "ready"].includes(draft.state) && run.tested_order?.length < plan.length);
  $("recover").disabled = busy;
  $("goals").hidden = !data.planner;
  $("board").hidden = !plan.length;
  $("start").hidden = !!data.planner && !reviewing;
  $("start").textContent = reviewing ? "Sprawdź i uruchom" : "▶　Nowy przebieg";
  $("start").disabled = busy || !!data.current;
  if (data.planner) {
    $("mode").textContent = "LIVE";
    $("driver").textContent =
      data.planner + " · " + Object.keys(data.drivers).join(" / ");
    $("propose").disabled =
      busy || !!data.current || draft.state === "planning";
    $("hint").textContent =
      draft.state === "planning"
        ? "Trwa przygotowywanie planu…"
        : draft.state === "failed"
          ? draft.error
          : reviewing
            ? (draft.resumed_from ? "Wznowienie z nowym limitem · " : "Plan do akceptacji · ") +
              draft.base.slice(0, 9) +
              " · " +
              draft.goal
            : run.goal ||
              "Planowanie korzysta z limitu modelu. Wykonanie wymaga zatwierdzenia planu.";
    if (draft.state === "ready") {
      $("history").insertAdjacentHTML(
        "afterbegin",
        '<option value="draft">Plan do akceptacji</option>',
      );
      $("history").value = data.id || "draft";
    }
    $("propose").textContent =
      draft.state === "planning" ? "Planowanie…" : "Zaplanuj zadania →";
    if (!plan.length) {
      flash("");
      return;
    }
    if (reviewing) tab = "info";
  }
  $("pause").hidden = ["idle", "stopping", "publishing"].includes(mode);
  $("stop").hidden = ["idle", "stopping", "publishing"].includes(mode);
  $("pause").textContent = mode === "running" ? "Wstrzymaj" : "Wznów";
  $("badge").innerHTML = status(
    ["pausing", "paused", "stopping"].includes(mode) ? mode : run.state,
  );
  flash(
    run.review?.findings?.join(" · ") || run.error ||
      (mode === "pausing" || mode === "stopping"
        ? "Zmiana nastąpi po zakończeniu bieżącej grupy zadań lub kontroli."
        : data.current && data.current !== data.id
          ? "W tle trwa inny przebieg. Wybierz go z listy."
          : ""),
  );
  $("bottom").textContent =
    (run.ref || "Brak przebiegów") +
    (run.head ? "  ·  " + run.head.slice(0, 10) : "");
  if (reviewing) $("badge").textContent = "Plan do akceptacji";
  metrics();
  graph();
  detail();
  roster();
}
async function refresh() {
  const ticket = ++seq;
  try {
    const next = await request("/state?id=" + encodeURIComponent(chosen));
    if (ticket !== seq) return;
    $("connection").textContent = "Połączono";
    $("connection").style.removeProperty("--state");
    $("refresh").textContent =
      "Aktualizacja " + new Date().toLocaleTimeString("pl-PL");
    const s = JSON.stringify(next);
    if (s !== signature) {
      render(next);
      signature = s;
    } else if (run.started_at && !run.finished_at) metrics();
  } catch (e) {
    $("connection").textContent = "Rozłączono";
    $("connection").style.setProperty("--state", "var(--red)");
    flash(e.message);
    signature = "";
  }
}
let approval, goalText, memoryIds;
async function control(a) {
  if (busy) return;
  busy = true;
  $("start").disabled = true;
  try {
    const r = await request("/control", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Scion": "control" },
      body: JSON.stringify({
        action: a,
        id: data.id,
        approval,
        memory_ids: a === "plan" ? memoryIds : undefined,
        goal: a === "plan" ? goalText : undefined,
      }),
    });
    chosen = ["plan", "recover"].includes(a) ? "draft" : r.id;
  } catch (e) {
    window.alert(e.message);
  } finally {
    busy = false;
    signature = "";
    await refresh();
  }
}
document.addEventListener("click", (e) => {
  const button = e.target.closest("[data-key]");
  if (button) {
    selected = button.dataset.key;
    graph();
    detail();
    if (button.classList.contains("link"))
      document
        .querySelector(".node.active")
        .scrollIntoView({ block: "center", inline: "center" });
  }
});
$("history").onchange = (e) => {
  chosen = e.target.value;
  refresh();
};
$("recover").onclick = () => control("recover");
$("pause").onclick = () =>
  control(data.control === "running" ? "pause" : "resume");
$("stop").onclick = $("start").onclick = (e) => {
  action = e.currentTarget.id;
  approval = data.draft?.id;
  $("modalTitle").textContent =
    action === "start" ? "Nowy przebieg" : "Zatrzymać przebieg?";
  $("modalText").textContent =
    action === "start"
      ? (data.demo
          ? "Lokalne demo bez wywołań modeli."
          : "Uruchomienie skonfigurowanych agentów może wiązać się z kosztami.") +
        "\nPo zaliczeniu kontroli powstanie nowa lokalna gałąź Git.\n\n" +
        data.next
          .map(
            (t, i) =>
              pad(i + 1) +
              "   " +
              t.title +
              "  ·  " +
              t.worker +
              " (" +
              (data.draft?.routing?.[t.id]?.model || data.drivers[t.worker]) +
              ")\n       " +
              t.paths.join(", ") +
              (t.depends_on?.length ? " · po: " + t.depends_on.join(", ") : ""),
          )
          .join("\n\n")
      : "Procesy zakończą bieżącą pracę. Wykonane zmiany zostaną w katalogach roboczych. Nie powstanie gałąź wynikowa.";
  $("confirm").textContent = action === "start" ? "Uruchom" : "Zatrzymaj";
  $("dialog").showModal();
};
$("propose").onclick = () => {
  goalText = $("goal").value.trim();
  if (!goalText) {
    $("goal").focus();
    $("hint").textContent = "Wpisz cel projektu.";
    return;
  }
  memoryIds = (data.memory || []).map(note => note.id);
  action = "plan";
  $("modalTitle").textContent = "Przygotować plan?";
  $("modalText").textContent =
    "Model " +
    data.planner +
    " przeanalizuje osobną kopię projektu " +
    data.repo +
    ". Operacja może zużyć limit lub środki. Zadania pozostaną do zatwierdzenia.\n\n" +
    goalText + (memoryIds.length ? "\n\nPamięć projektu\n" + data.memory.map(n => "• " + n.text).join("\n") : "");
  $("confirm").textContent = "Przygotuj plan";
  $("dialog").showModal();
};
$("close").onclick = () => $("dialog").close();
$("confirm").onclick = () => {
  $("dialog").close();
  control(action);
};
for (const k of ["info", "diff"])
  $(k).onclick = () => {
    tab = k;
    detail();
  };
for (const k of ["plus", "minus", "fit"])
  $(k).onclick = () => {
    zoom =
      k === "fit"
        ? 0
        : Math.min(
            1.7,
            Math.max(
              0.4,
              parseInt($("fit").textContent) / 100 +
                (k === "plus" ? 0.1 : -0.1),
            ),
          );
    graph();
  };
window.onresize = graph;
refresh();
setInterval(refresh, 2000);
