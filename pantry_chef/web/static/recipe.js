const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const recipeId = Number(location.pathname.split("/").pop());
const params = new URLSearchParams(location.search);
let units = params.get("units") || "metric";
const have = params.get("have") || "";

// The server accepts up to 20x; beyond that a recipe is a different recipe.
const MAX_SCALE = 20;
// For a book that gives no servings there is no count to step through, so the
// stepper walks these multipliers instead.
const MULTIPLIERS = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 6, 8];

let scale = clampScale(Number(params.get("scale")) || 1);
let current = null;          // the recipe as last loaded
let request = 0;             // so a slow response cannot overwrite a newer one

function clampScale(value) {
  return Math.min(MAX_SCALE, Math.max(0.05, value));
}

const ICONS = {
  // A pan for cooking, a basket for shopping: one picture per job.
  cook: `<svg viewBox="0 0 24 24" fill="none" aria-hidden="true" stroke="currentColor"
    stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M3 12h13v4a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4zM16 13h5"/>
    <path d="M8 8c0-1.5 1-1.5 1-3M12 8c0-1.5 1-1.5 1-3"/></svg>`,
};

// Most specific first: a dessert filed under "lunch" should read as dessert.
const MEAL_PRIORITY = ["dessert", "breakfast", "snack", "side", "dinner", "lunch"];

function chooseCategory(r) {
  // The meal type leads, because it is derived and consistent. A book's own
  // chapter heading sounds better when it is real, but in practice many are
  // placeholders ("Chapter 3") or, worse, the previous recipe's title picked
  // up as a heading — so it is only a fallback.
  for (const meal of MEAL_PRIORITY) {
    if ((r.meals || []).includes(meal)) return meal;
  }
  const section = (r.section || "").trim();
  const useless = /^(chapter|part|section)\s*[\divxlc]*$/i.test(section);
  if (section && !useless && section.length <= 40) return section;
  return "Recipe";
}

function fmtTime(m, estimate) {
  if (m == null) return "—";
  const text = m < 60 ? m + " min"
    : (m % 60 ? Math.floor(m / 60) + " h " + (m % 60) + " min" : m / 60 + " h");
  return estimate ? "~" + text : text;
}

function fmtFactor(f) {
  const nice = { 0.25: "¼", 0.5: "½", 0.75: "¾", 1.5: "1½" };
  return nice[f] || String(Math.round(f * 100) / 100);
}

async function fetchRecipe() {
  const query = new URLSearchParams({ units });
  if (have) query.set("have", have);
  if (scale !== 1) query.set("scale", String(scale));
  const res = await fetch(`/api/recipe/${recipeId}?` + query);
  if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
  return res.json();
}

// --- servings ---------------------------------------------------------------

function targetServings(r) {
  return r.servings_base ? Math.max(1, Math.round(r.servings_base * r.scale)) : null;
}

/** What the page calls the current quantity: "6 servings", "×2", "4 to 6". */
function servingsLabel(r) {
  const target = targetServings(r);
  if (target) return `${target} serving${target === 1 ? "" : "s"}`;
  return r.scale === 1 ? "" : `×${fmtFactor(r.scale)} the book’s amounts`;
}

function nextScale(r, direction) {
  const base = r.servings_base;
  if (base) {
    const most = Math.floor(base * MAX_SCALE);
    const target = Math.min(most, Math.max(1, targetServings(r) + direction));
    return target / base;
  }
  let i = MULTIPLIERS.findIndex(m => m >= r.scale - 1e-9);
  if (i === -1) i = MULTIPLIERS.length - 1;
  if (direction < 0 && MULTIPLIERS[i] > r.scale + 1e-9) i -= 1;   // between two steps
  return MULTIPLIERS[Math.min(MULTIPLIERS.length - 1, Math.max(0, i + direction))];
}

function servingsCell(r) {
  const target = targetServings(r);
  const value = target ? String(target) : `×${fmtFactor(r.scale)}`;
  const book = (r.servings || "").trim();
  let from = "";
  if (r.scale !== 1) from = book ? `book: ${book}` : "book gives no servings";
  else if (!target) from = "book gives no servings";
  else if (book && book !== String(target)) from = book;       // "4 to 6", "8 scones"

  const less = nextScale(r, -1), more = nextScale(r, +1);
  return `<dt>${target ? "Serves" : "Amounts"}</dt>
    <dd><span class="stepper${r.scale !== 1 ? " scaled" : ""}">
      <button type="button" class="step" data-scale="${less}" ${less === r.scale ? "disabled" : ""}
              aria-label="Fewer servings">−</button>
      <output aria-live="polite" aria-label="Servings">${esc(value)}</output>
      <button type="button" class="step" data-scale="${more}" ${more === r.scale ? "disabled" : ""}
              aria-label="More servings">+</button>
    </span></dd>
    ${from ? `<dd class="from">${esc(from)}</dd>` : ""}`;
}

/** One row per ingredient: the amount in its own column, so every number can be
 *  seen to change when the servings do. */
function ingredientRows(r) {
  return (r.ingredients || []).map(i => {
    const classes = [i.have ? "have" : "", i.staple ? "staple" : ""].filter(Boolean).join(" ");
    const note = i.unscaled
      ? `<span class="why unscaled">Amount not adjusted: scale it by eye</span>`
      : i.staple ? `<span class="why">Store cupboard</span>` : "";
    const got = i.have
      ? ` <span class="got" aria-hidden="true">✓</span><span class="sr-only">(you have this)</span>` : "";
    const item = i.item ?? (i.line || i.display);
    // A number stays on the line with its unit: "2 tablespoons", not "2 / tablespoons".
    const amount = esc(i.amount).replace(/^(\S+) (\S+)/, "$1&nbsp;$2");
    return `<tr class="${classes}"><td class="amt">${amount}</td>`
      + `<td>${esc(item)}${got}${note}</td></tr>`;
  }).join("");
}

function scaleNote(r) {
  if (r.scale === 1) return "";
  const book = (r.servings || "").trim();
  return `Scaled ×${esc(fmtFactor(r.scale))}${book ? ` from the book’s ${esc(book)}` : ""}.
    <button type="button" class="linkish" data-scale="1">Reset</button>`;
}

function methodNote(r) {
  if (r.scale === 1) return "";
  return "The method is as the book wrote it: cooking times, pan sizes and any "
    + "amounts it mentions are for the original quantity.";
}

/** Redraw only what scaling changes, so the photo and scroll position stay put. */
function paintScaled(r) {
  document.getElementById("servingsFact").innerHTML = servingsCell(r);
  document.getElementById("ingredientList").innerHTML = ingredientRows(r);
  const note = document.getElementById("scaleNote");
  note.innerHTML = scaleNote(r);
  note.hidden = r.scale === 1;
  const method = document.getElementById("methodNote");
  method.textContent = methodNote(r);
  method.hidden = r.scale === 1;
  paintShopping(r);
  window.PantryCook?.init(r);
}

// --- the shopping list ---------------------------------------------------------

const BASKET = `<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"
  stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
  <path d="M3 9h18l-1.6 9.2a2 2 0 0 1-2 1.8H6.6a2 2 0 0 1-2-1.8zM8 9l3-5M16 9l-3-5"/></svg>`;

/** "Add to shopping list", "On your list", or "Update the list to 6 servings". */
function paintShopping(r) {
  const button = document.getElementById("shopToggle");
  if (!button) return;
  const on = r.shopping;
  const same = on && Math.abs(on.scale - r.scale) < 1e-9;
  const label = servingsLabel(r);
  let text;
  if (!on) text = "Add to shopping list";
  else if (same) text = "On your shopping list ✓";
  else text = `Update the list to ${label || `×${fmtFactor(r.scale)}`}`;
  button.innerHTML = `${BASKET}<span>${esc(text)}</span>`;
  button.setAttribute("aria-pressed", String(Boolean(same)));
  button.title = same ? "Take it off the list" : (label ? `For ${label}` : "");
}

async function toggleShopping() {
  const r = current;
  const button = document.getElementById("shopToggle");
  const same = r.shopping && Math.abs(r.shopping.scale - r.scale) < 1e-9;
  button.disabled = true;
  try {
    const res = await fetch(`/api/shopping/recipes/${recipeId}`, same
      ? { method: "DELETE" }
      : { method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scale: r.scale }) });
    if (!res.ok) throw new Error(res.statusText);
    const data = await res.json();
    r.shopping = data.scale == null ? null : { scale: data.scale };
    paintShopping(r);
    window.PantryNav?.setShoppingCount(data.recipes);
  } catch (_) {
    button.querySelector("span").textContent = "Could not update the list — try again";
  } finally {
    button.disabled = false;
  }
}

async function setScale(next) {
  scale = clampScale(next);
  const query = new URLSearchParams(location.search);
  if (scale === 1) query.delete("scale"); else query.set("scale", String(scale));
  const search = query.toString();
  history.replaceState(history.state, "",
    location.pathname + (search ? "?" + search : "") + location.hash);

  const mine = ++request;
  try {
    const r = await fetchRecipe();
    if (mine !== request) return;
    current = r;
    paintScaled(r);
  } catch (_) {
    if (mine === request) document.getElementById("scaleNote").textContent =
      "Could not rescale — is the server still running?";
  }
}

// --- the page -------------------------------------------------------------------

async function load() {
  let r;
  try {
    r = await fetchRecipe();
  } catch (err) {
    document.getElementById("page").innerHTML =
      `<div class="empty">${esc(err.message)}</div>`;
    return;
  }
  current = r;

  document.title = r.title + " · Pantry Chef";
  const category = chooseCategory(r);

  const tags = [
    ...(r.cuisine ? [r.cuisine] : []),
    ...(r.diets || []).filter(d => d === "vegetarian" || d === "vegan"),
  ].map(t => `<span class="tag">${esc(t)}</span>`);
  if (r.allergens && r.allergens.length)
    tags.push(`<span class="tag warn">contains ${r.allergens.map(esc).join(", ")}</span>`);

  const hasSteps = (r.steps || []).length > 0;
  const steps = hasSteps
    ? `<ol>${r.steps.map(s => `<li>${esc(s)}</li>`).join("")}</ol>`
    : `<p class="note">No method was captured for this recipe — see the book, page ${r.page || "?"}.</p>`;
  const timerCount = (r.step_timers || []).reduce((n, list) => n + list.length, 0);

  const caveat = [
    r.diet_caveats || "",
    r.n_unknown ? `${r.n_unknown} ingredient${r.n_unknown > 1 ? "s" : ""} not recognised, so the allergen list may be incomplete.` : "",
  ].filter(Boolean).join(" ");
  const shelf = category.charAt(0).toUpperCase() + category.slice(1);

  document.getElementById("page").innerHTML = `
    <article class="card-page">
      <p class="shelf">${esc(shelf)}, from <em>${esc(r.book)}</em>${r.page ? `, page ${r.page}` : ""}</p>
      <h2 class="recipe-title">${esc(r.title)}</h2>
      <p class="edit-notice" id="editNotice" role="status" hidden></p>
      ${r.edit && r.edit.edited ? `<p class="edited-note">Corrected by you: ${
        esc(r.edit.fields.map(f => EDIT_NAMES[f] || f).join(", "))}.
        <button type="button" class="linkish" data-edit-open>Edit</button> or
        <button type="button" class="linkish" id="undoEdits">go back to the book’s version</button></p>`
        : ""}
      ${tags.length ? `<div class="tags">${tags.join("")}</div>` : ""}

      <div class="top${r.has_image ? "" : " no-photo"}">
        ${r.has_image ? `<img class="hero" id="heroImage" src="${esc(r.image_url)}"
             alt="${esc(r.title)}" loading="lazy">` : ""}
        <div>
          <dl class="facts">
            <div id="servingsFact"></div>
            <div><dt>Time</dt><dd>${esc(fmtTime(r.total_minutes, r.time_is_estimate))}</dd></div>
            <div><dt>Difficulty</dt><dd>${esc(r.difficulty || "—")}</dd></div>
          </dl>
          <div class="cook-cta">
            ${hasSteps ? `<button type="button" class="go" id="cookStart">${ICONS.cook}Start cooking</button>` : ""}
            <button type="button" class="shop-toggle" id="shopToggle"></button>
            ${hasSteps ? `<p class="note">One step at a time, large enough to read from the stove${
              timerCount ? `, with ${timerCount} timer${timerCount === 1 ? "" : "s"} ready to start` : ""}.</p>` : ""}
          </div>
        </div>
      </div>

      <div class="columns">
        <section class="ingredients">
          <h2>Ingredients</h2>
          <p class="scale-note" id="scaleNote" hidden></p>
          <table class="ing-table"><tbody id="ingredientList"></tbody></table>
        </section>
        <section class="directions">
          <h2>Method</h2>
          <p class="method-note" id="methodNote" hidden></p>
          ${steps}
        </section>
      </div>

      ${caveat ? `<p class="caveat">${esc(caveat)}</p>` : ""}

      <div class="tools">
        <span class="note">Amounts shown in ${units === "metric" ? "metric" : "the book's original units"}.</span>
        <button class="ghost fav-toggle" id="favToggle" type="button"
                aria-pressed="${r.is_favourite ? "true" : "false"}">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.3s-7.3-4.5-9.3-9.1C1.3 7.9 3.3 4.4 6.8 4.4c2 0 3.5 1.1 4.2 2.6h2c.7-1.5 2.2-2.6 4.2-2.6 3.5 0 5.5 3.5 4.1 6.8-2 4.6-9.3 9.1-9.3 9.1z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>
          <span>${r.is_favourite ? "Saved" : "Save to favourites"}</span>
        </button>
        <button class="ghost" type="button" data-edit-open>Edit recipe</button>
        <button class="ghost" id="units">Show ${units === "metric" ? "original units" : "metric"}</button>
        <button class="ghost" id="print">Print</button>
        ${r.mealie ? `<span id="mealieSlot">${mealieControl(r.mealie)}</span>` : ""}
      </div>

      ${r.time_is_estimate ? `<p class="source">The time is an estimate; the book doesn’t give one.
        <button type="button" class="linkish" data-edit-open>Correct it</button></p>` : ""}
    </article>`;

  paintScaled(r);

  // A photo that cannot be read should leave no gap; bound here rather than as
  // an inline onerror, which the Content-Security-Policy forbids.
  const hero = document.getElementById("heroImage");
  if (hero) hero.addEventListener("error", () => hero.remove());

  const favButton = document.getElementById("favToggle");
  favButton.onclick = async () => {
    const saved = favButton.getAttribute("aria-pressed") === "true";
    favButton.disabled = true;
    try {
      const res = await fetch(`/api/favourites/${recipeId}`,
                              { method: saved ? "DELETE" : "PUT" });
      if (!res.ok) throw new Error(res.statusText);
      const data = await res.json();
      favButton.setAttribute("aria-pressed", String(data.is_favourite));
      favButton.querySelector("span").textContent =
        data.is_favourite ? "Saved" : "Save to favourites";
    } catch (_) {
      favButton.querySelector("span").textContent = "Could not save — try again";
    } finally {
      favButton.disabled = false;
    }
  };

  document.getElementById("units").onclick = () => {
    units = units === "metric" ? "original" : "metric";
    const next = new URLSearchParams(location.search);
    next.set("units", units);
    history.replaceState(history.state, "", location.pathname + "?" + next + location.hash);
    load();
  };
  document.getElementById("print").onclick = () => window.print();

  const start = document.getElementById("cookStart");
  if (start) start.onclick = () => window.PantryCook.open(current, servingsLabel(current));
  document.getElementById("shopToggle").onclick = toggleShopping;
  if (location.hash === "#cook" && hasSteps && !window.PantryCook.isOpen()) {
    window.PantryCook.open(current, servingsLabel(current));
  }

  const mealieButton = document.getElementById("mealieSend");
  if (mealieButton) mealieButton.onclick = sendToMealie;

  const undo = document.getElementById("undoEdits");
  if (undo) undo.onclick = undoEdits;
  if (location.hash === "#edit" && !window.PantryEdit.isOpen()) openEditor();
}

// --- Mealie -----------------------------------------------------------------------

/** A link to the recipe in Mealie once it is there, otherwise a button to send it. */
function mealieControl(state) {
  return state.url
    ? `<a class="ghost" id="mealieLink" href="${esc(state.url)}" target="_blank"
         rel="noopener">Open in Mealie ↗</a>`
    : `<button class="ghost" type="button" id="mealieSend">Send to Mealie</button>`;
}

async function sendToMealie() {
  const button = document.getElementById("mealieSend");
  button.disabled = true;
  button.textContent = "Sending…";
  try {
    const res = await fetch(`/api/mealie/recipes/${recipeId}`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    current.mealie = { url: data.url };
    document.getElementById("mealieSlot").innerHTML = mealieControl(current.mealie);
    const notes = {
      linked: "Mealie already had a recipe with this name, so that one is linked instead.",
      already: "This recipe was already in Mealie.",
    };
    const note = [notes[data.status], data.message].filter(Boolean).join(" ");
    if (note) noteSaved({ text: note });
  } catch (err) {
    button.disabled = false;
    button.textContent = "Send to Mealie";
    noteSaved({ text: `Not sent to Mealie: ${err.message}` });
  }
}

// --- corrections ----------------------------------------------------------------

const EDIT_NAMES = {
  title: "title", servings: "servings", total_minutes: "time",
  ingredients: "ingredients", instructions: "method",
};

async function openEditor() {
  try {
    await window.PantryEdit.open(recipeId, async (result) => {
      if (!result) return;                 // cancelled: the card is as it was
      await load();
      noteSaved(result);
    });
  } catch (err) {
    noteSaved({ error: err.message });
  }
}

function noteSaved(result) {
  const el = document.getElementById("editNotice");
  if (!el) return;
  let text;
  if (result.text) text = result.text;
  else if (result.error) text = `Could not open the editor: ${result.error}`;
  else if (result.reverted || !result.changed.length) text = "This is the book’s version again.";
  else text = "Saved. Search, the filters and the allergen check now use your version.";
  if (result.folded && result.folded.length) {
    text += ` Not listed separately: ${result.folded.map(l => `“${l}”`).join(", ")} — `
      + "each repeats an ingredient already listed, or names no ingredient. "
      + "Your lines are kept in the editor.";
  }
  el.textContent = text;
  el.hidden = false;
  el.scrollIntoView({ block: "nearest" });
}

async function undoEdits() {
  if (!window.confirm("Undo all your corrections and go back to the book’s version?")) return;
  const res = await fetch(`/api/recipe/${recipeId}/edit`, { method: "DELETE" });
  await load();
  noteSaved(res.ok ? { reverted: true } : { error: res.statusText });
}

// Forward into #edit or #cook, or a link that changes only the hash, opens the
// editor or cook mode just as loading the page at that address does.
window.addEventListener("popstate", () => {
  if (!current) return;
  if (location.hash === "#edit" && !window.PantryEdit.isOpen()) openEditor();
  if (location.hash === "#cook" && !window.PantryCook.isOpen() && (current.steps || []).length) {
    window.PantryCook.open(current, servingsLabel(current));
  }
});

// One listener for the stepper, the reset link and the edit links, which are
// redrawn with the page and so cannot keep handlers of their own.
document.getElementById("page").addEventListener("click", (e) => {
  const button = e.target.closest("[data-scale]");
  if (button && !button.disabled) setScale(Number(button.dataset.scale));
  if (e.target.closest("[data-edit-open]")) openEditor();
});

load();
