/* Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab) */
(function () {
  "use strict";

  const PAGE = "/antechamber/rooms/page/reader";
  const RETURN_KEY = "antechamber-reader-return";
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  // Every view is its own address, so Back works and a message id survives a reload or a sign-in.
  const at = new URLSearchParams(window.location.search);

  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[c]));

  const meta = (name) => {
    const el = document.querySelector(`meta[name="${name}"]`);
    return el ? (el.getAttribute("content") || "").trim() : "";
  };

  const link = (params) => `${PAGE}?${new URLSearchParams(params).toString()}`;

  function day(iso) {
    const d = new Date(iso || "");
    return Number.isNaN(d.getTime()) ? "" : `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
  }

  function show(html, title) {
    document.getElementById("main").innerHTML = html;
    if (title) {
      document.getElementById("reader-title").textContent = title;
      document.title = `${title} — Antechamber`;
    }
  }

  // The reader answers "not found" to anyone but the owner, so a 404 here means there is no session.
  async function api(path, params) {
    const query = params ? `?${new URLSearchParams(params).toString()}` : "";
    let res;
    try {
      res = await fetch(path + query, { headers: { "X-Antechamber-CSRF": meta("antechamber-csrf") } });
    } catch (_err) {
      throw new Error("down");
    }
    if (res.status === 403 || res.status === 404) throw new Error("signed-out");
    if (!res.ok) throw new Error("down");
    return res.json();
  }

  function signedOut() {
    try {
      window.localStorage.setItem(RETURN_KEY, JSON.stringify({ query: window.location.search || "?", at: Date.now() }));
    } catch (_err) {
      // storage is off: sign in, then follow the link again
    }
    const cmd = meta("antechamber-rooms-command");
    const run = cmd ? `Run <code class="code-inline">${esc(cmd)}</code>` : "Open Rooms from the terminal";
    show(`<section class="panel"><p role="alert" class="meta">You're not signed in. ${run} on this computer within 15 minutes and you'll come back here.</p></section>`);
  }

  function down() {
    const cmd = meta("antechamber-status-command") || "antechamber engine status";
    show(`<section class="panel"><p role="alert" class="meta">Your engine could not answer. Run <code class="code-inline">${esc(cmd)}</code> to see why, then reload.</p></section>`);
  }

  function row(shelf, item) {
    const inner = `<span class="shelf-name">${esc(item.title)}</span>
      <span class="meta">${[day(item.date), item.detail].filter(Boolean).map(esc).join(" · ")}</span>
      ${item.snippet ? `<span class="reader-text">${esc(item.snippet)}</span>` : ""}`;
    if (!item.open) return `<li class="reader-row"><div class="reader-item">${inner}</div></li>`;
    const target = link({ shelf, ...item.open });
    return `<li class="reader-row"><a class="reader-item" href="${esc(target)}">${inner}</a></li>`;
  }

  async function shelves() {
    const got = await api("/antechamber/rooms/shelves");
    const rows = (got.shelves || [])
      .map((sh) => row(sh.name, { title: sh.label || sh.name, detail: sh.about, open: {} }))
      .join("");
    show(`<section class="panel" aria-label="Shelves">${
      rows ? `<ul class="reader-list">${rows}</ul>` : '<p class="meta">No shelves are configured.</p>'
    }</section>`, "Reader");
  }

  async function shelfView(shelf) {
    const q = at.get("q") || "";
    const offset = at.get("offset") || "0";
    const listed = await api("/antechamber/rooms/reader/list", { shelf, offset: q ? "0" : offset });
    if (!listed.found) return missing(listed);
    const got = q ? await api("/antechamber/rooms/reader/search", { shelf, q }) : listed;
    const items = got.items || [];
    let empty = "";
    if (!items.length) {
      if (q) empty = "Nothing matched.";
      else empty = listed.listing ? "Nothing here yet." : "This shelf can only be searched.";
    }
    const note = got.note ? `<p class="meta">${esc(got.note)}</p>` : "";
    show(`<form class="search-row" id="search" role="search">
        <input class="control" type="search" name="q" aria-label="Search this shelf" placeholder="Search this shelf" value="${esc(q)}">
        <button type="submit" class="btn">Search</button>
      </form>
      <a class="reader-link" href="${esc(q ? link({ shelf }) : PAGE)}">${q ? "Clear search" : "All shelves"}</a>
      <section class="panel" aria-label="${q ? "Search results" : "On this shelf"}">
        ${note}
        ${empty ? `<p class="meta">${esc(empty)}</p>` : `<ul class="reader-list">${items.map((i) => row(shelf, i)).join("")}</ul>`}
        ${!q && got.next ? `<a class="reader-link" href="${esc(link({ shelf, offset: got.next }))}">Next page</a>` : ""}
      </section>`, listed.label);
    document.getElementById("search").addEventListener("submit", (e) => {
      e.preventDefault();
      const asked = e.target.elements.q.value.trim();
      window.location.assign(asked ? link({ shelf, q: asked }) : link({ shelf }));
    });
  }

  const back = (shelf) =>
    `<a class="reader-link" href="${esc(shelf ? link({ shelf }) : PAGE)}">${shelf ? "Back to the shelf" : "All shelves"}</a>`;

  function missing(got) {
    const quotes = (got.quotes || [])
      .map((q) => `<div class="message">
          <p class="reader-text">${esc(q.quote)}</p>
          <p class="meta">${[day(q.date), q.fact].filter(Boolean).map(esc).join(" · ")}</p>
        </div>`)
      .join("");
    show(`${back("")}<section class="panel"><p class="meta">${esc(got.message || "Not found.")}</p>${quotes}</section>`);
  }

  function message(m, hit, shelf) {
    const source = shelf && m.id ? `<a class="reader-link" href="${esc(link({ message: m.id }))}">Open in its conversation</a>` : "";
    return `<article class="message${m.id === hit ? " message-hit" : ""}"${m.id === hit ? ' id="hit" aria-current="true"' : ""}>
      <p class="meta">${[m.sender, day(m.date)].filter(Boolean).map(esc).join(" · ")}</p>
      <p class="reader-text">${esc(m.text)}</p>
      ${source}
    </article>`;
  }

  function item(got) {
    if (!got.found) return missing(got);
    const shelf = got.shelf || "";
    if (got.view === "conversation") {
      const pager = (from, id, label) => {
        if (from !== null && from !== undefined) {
          return `<a class="reader-link" href="${esc(link({ shelf, thread: got.thread, from }))}">${label}</a>`;
        }
        return id ? `<a class="reader-link" href="${esc(link({ message: id }))}">${label}</a>` : "";
      };
      show(`${back(shelf)}<section class="panel" aria-label="Conversation">
          ${got.note ? `<p class="meta">${esc(got.note)}</p>` : ""}
          ${pager(got.earlier, got.earlier_id, "Earlier messages")}
          ${got.messages.map((m) => message(m, got.hit, "")).join("")}
          ${pager(got.later, got.later_id, "Later messages")}
        </section>`, got.title);
      const hit = document.getElementById("hit");
      if (hit) hit.scrollIntoView({ block: "center" });
      return;
    }
    if (got.view === "chatnote") {
      const fields = (got.fields || []).map((f) => `<p class="meta">${esc(f.name)}: ${esc(f.value)}</p>`).join("");
      const lines = (got.lines || []).map((m) => message(m, "", shelf)).join("");
      show(`${back(shelf)}<section class="panel" aria-label="Chat note">
          <p class="meta">${esc(day(got.date))}</p>
          <p class="reader-text">${esc(got.text)}</p>
          ${fields}
        </section>
        ${lines ? `<section class="panel" aria-label="Source lines"><h2 class="panel-heading">Source lines</h2>${lines}</section>` : ""}`, got.title);
      return;
    }
    // Notes are shown as the text they are: nothing in a file is ever run or loaded.
    show(`${back(shelf)}<section class="panel">
        ${got.detail ? `<p class="meta">${esc(got.detail)}</p>` : ""}
        <div class="reader-text">${esc(got.text)}</div>
      </section>`, got.title);
  }

  async function init() {
    const shelf = at.get("shelf") || "";
    const params = {};
    ["shelf", "path", "id", "thread", "from"].forEach((k) => {
      if (at.get(k)) params[k] = at.get(k);
    });
    try {
      if (at.get("message")) {
        const asked = { id: at.get("message") };
        if (shelf) asked.shelf = shelf;
        item(await api("/antechamber/rooms/reader/message", asked));
      } else if (params.path || params.id || params.thread) {
        item(await api("/antechamber/rooms/reader/open", params));
      } else if (shelf) {
        await shelfView(shelf);
      } else {
        await shelves();
      }
    } catch (err) {
      if (err && err.message === "signed-out") signedOut();
      else down();
    }
  }

  init();
})();
