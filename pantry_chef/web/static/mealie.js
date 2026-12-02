// The library page's Mealie panel: send the whole library, or one book, to a
// Mealie server, and follow the export as it runs. Book titles come from the
// books themselves, so everything shown goes through esc().
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function api(url, options) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    return data;
  }

  const post = (body) => ({
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

  let polling = null;

  async function load() {
    let info;
    try {
      info = await api("/api/mealie?check=true");
    } catch (err) {
      $("mealieStatus").textContent = `Could not ask the server: ${err.message}`;
      return;
    }
    if (!info.configured) {
      $("mealieStatus").innerHTML = "Not set up. To send recipes to "
        + "<a href=\"https://mealie.io\" rel=\"noopener\">Mealie</a>, set "
        + "<code>MEALIE_URL</code> and <code>MEALIE_TOKEN</code> where Pantry Chef runs "
        + "and restart it. The token is made in Mealie under Profile → API Tokens.";
      return;
    }
    $("mealieStatus").innerHTML = info.reachable
      ? `Connected to <b>${esc(info.server)}</b>. Recipes already there are skipped; `
        + "one with the same name is linked, not copied twice."
      : `<span style="color:var(--bad)">Set up for ${esc(info.server)}, but not reachable: `
        + `${esc(info.error)}</span>`;
    $("mealieControls").hidden = false;
    if (info.job) render(info.job);
    if (info.job && info.job.state === "running") watch();
    loadBooks();
  }

  async function loadBooks() {
    let data;
    try {
      data = await api("/api/mealie/books");
    } catch (err) {
      $("mealieBooks").innerHTML = `<p class="note">${esc(err.message)}</p>`;
      return;
    }
    if (!data.books.length) {
      $("mealieBooks").innerHTML = "<p class=\"note\">No books with recipes yet.</p>";
      return;
    }
    $("mealieBooks").innerHTML = `<table>
      <thead><tr><th>Book</th><th class="right">In Mealie</th><th></th></tr></thead>
      <tbody>${data.books.map(b => `<tr>
        <td>${esc(b.title)}${b.author ? `<div class="note">${esc(b.author)}</div>` : ""}</td>
        <td class="right">${b.n_sent} of ${b.n_recipes}</td>
        <td class="right"><button type="button" class="ghost" data-book="${Number(b.id)}"
          ${b.n_sent >= b.n_recipes ? "title=\"Checks Mealie again and sends anything missing\"" : ""}
          >Send</button></td>
      </tr>`).join("")}</tbody></table>`;
  }

  async function start(bookIds) {
    try {
      render(await api("/api/mealie/export", post({ book_ids: bookIds })));
      watch();
    } catch (err) {
      $("mealieProgress").hidden = false;
      $("mealieCurrent").innerHTML = `<span style="color:var(--bad)">${esc(err.message)}</span>`;
    }
  }

  function watch() {
    clearInterval(polling);
    polling = setInterval(poll, 1000);
  }

  async function poll() {
    const info = await api("/api/mealie").catch(() => null);
    if (!info || !info.job) return;
    render(info.job);
    if (info.job.state !== "running") {
      clearInterval(polling);
      polling = null;
      loadBooks();
    }
  }

  function render(job) {
    const running = job.state === "running";
    $("mealieProgress").hidden = false;
    $("mealieAll").disabled = running;
    $("mealieCancel").disabled = !running;
    document.querySelectorAll("#mealieBooks [data-book]").forEach(b => { b.disabled = running; });
    $("mealieTrack").classList.toggle("idle", !running);
    $("mealieBar").style.width = (job.total ? Math.round(100 * job.done / job.total) : 0) + "%";

    const verb = { running: "Sending", done: "Sent", cancelled: "Stopped sending",
                   failed: "Could not finish sending" }[job.state] || "Sending";
    let line = `${verb} <b>${esc(job.label)}</b>`;
    if (running && job.current) line += ` — ${esc(job.current)}`;
    if (job.error) line += `<br><span style="color:var(--bad)">${esc(job.error)}</span>`;
    $("mealieCurrent").innerHTML = line;

    const c = job.counts;
    const parts = [`<span><b>${job.done}</b> of ${job.total} recipes</span>`];
    if (c.sent) parts.push(`<span><b>${c.sent}</b> sent</span>`);
    if (c.already) parts.push(`<span><b>${c.already}</b> already there</span>`);
    if (c.linked) parts.push(`<span><b>${c.linked}</b> same name, linked</span>`);
    if (c.failed) parts.push(`<span style="color:var(--bad)"><b>${c.failed}</b> failed</span>`);
    $("mealieCounts").innerHTML = parts.join("");

    const problems = job.problems || [];
    $("mealieProblems").hidden = !problems.length;
    $("mealieProblems").innerHTML = problems.slice(-12).map(p =>
      `<li><a href="/recipe/${Number(p.id)}" target="_blank" rel="noopener">${esc(p.title)}</a>`
      + ` — ${esc(p.message)}</li>`).join("");
  }

  $("mealieAll").addEventListener("click", () => {
    if (window.confirm("Send every recipe in the library to Mealie? "
                       + "Recipes already there are skipped.")) start(null);
  });
  $("mealieCancel").addEventListener("click", () => api("/api/mealie/export/cancel", post({}))
    .then(r => r.job && render(r.job)).catch(() => {}));
  $("mealieBooks").addEventListener("click", (e) => {
    const button = e.target.closest("[data-book]");
    if (button && !button.disabled) start([Number(button.dataset.book)]);
  });

  load();
})();
