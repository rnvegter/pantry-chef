// The library page's "Books no longer on disk" panel. Indexing only adds, so a
// deleted or moved book stays in the library until the user removes it here.
// Titles and paths come from the books and the filesystem: always through esc().
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  let missing = [];

  async function api(url, options) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    return data;
  }

  function render(data, done) {
    missing = data.missing || [];
    const unreachable = data.unreachable || [];
    $("missingPanel").hidden = !missing.length && !unreachable.length && !done;

    let summary = "";
    if (done) summary = `Removed ${plural(done.books, "book")} and ${plural(done.recipes, "recipe")}. `;
    if (missing.length) {
      summary += `${plural(missing.length, "book")} with ${plural(data.recipes, "recipe")} `
        + `${missing.length === 1 ? "is" : "are"} still in the library, but `
        + `${missing.length === 1 ? "its file is" : "their files are"} gone from the folder. Removing `
        + `${missing.length === 1 ? "it" : "them"} keeps your favourites, corrections and `
        + "shopping list: they come back if the book returns to the same place.";
    } else if (done) {
      summary += "Every book in the library is on disk.";
    }
    $("missingSummary").textContent = summary.trim();
    $("missingSummary").hidden = !summary;

    $("missingDetails").hidden = !missing.length;
    $("missingActions").hidden = !missing.length;
    $("missingList").innerHTML = missing.map(b =>
      `<li><b>${esc(b.title)}</b>${b.author ? ` · ${esc(b.author)}` : ""}`
      + ` · ${plural(Number(b.n_recipes), "recipe")}<br>`
      + `<span class="note">${esc(b.path)}</span></li>`).join("");

    $("missingUnreachable").hidden = !unreachable.length;
    $("missingUnreachable").textContent = unreachable.map(u =>
      `Not checked: ${u.path} is missing or empty, so its ${plural(Number(u.books), "book")}`
      + " stay as they are. An unmounted share or unplugged drive looks like this.").join(" ");
  }

  async function load() {
    try {
      render(await api("/api/library/missing"));
    } catch (err) {
      $("missingPanel").hidden = false;
      $("missingSummary").textContent = `Could not check for missing books: ${err.message}`;
    }
  }

  $("missingRemove").addEventListener("click", async () => {
    if (!missing.length) return;
    const recipes = missing.reduce((n, b) => n + Number(b.n_recipes), 0);
    if (!window.confirm(`Remove ${plural(missing.length, "book")} and ${plural(recipes, "recipe")} `
                        + "from the library? The files are already gone; nothing on disk changes.")) {
      return;
    }
    const button = $("missingRemove");
    button.disabled = true;
    try {
      const data = await api("/api/library/missing/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ book_ids: missing.map(b => b.id) }),
      });
      render(data, data.removed);
    } catch (err) {
      $("missingSummary").textContent = `Nothing removed: ${err.message}`;
    } finally {
      button.disabled = false;
    }
  });

  load();
})();
