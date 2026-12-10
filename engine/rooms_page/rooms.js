/* Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab) */
(function () {
  "use strict";

  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const DEFAULT_APPS = [
    { slug: "claude-code", name: "Claude Code" },
    { slug: "codex", name: "Codex" },
    { slug: "antigravity", name: "Antigravity" },
  ];
  const APP_LABELS = {
    "claude-code": "Claude Code",
    codex: "Codex",
    antigravity: "Antigravity",
  };
  const READER_PAGE = "/antechamber/rooms/page/reader";
  const RETURN_KEY = "antechamber-reader-return";
  const SHARED_KEY_LINE =
    "These agents share this app's key, so they can speak as each other. To keep them apart, give each its own app setup.";
  const REMOTE_WARNING =
    "Reached through your tunnel. Anyone holding this room's key could read what it reads.";
  const SEALED_MARKER_LINE =
    'Only rooms switched on here see your Private facts. Any other room may see a sealed marker that says only "private", with nothing about what it holds. A new room starts switched off.';

  const st = {
    tab: "apps",
    loading: true,
    engineDown: false,
    signedOut: false,
    signedOutMessage: "",
    busy: false,
    status: "",
    engine: { location: "local", computer_name: "", tunnel: false, apps: DEFAULT_APPS },
    rooms: [],
    agents: [],
    shelves: [],
    grants: [],
    oldNames: [],
    confirmCancel: null,
    confirmPrivate: null, // { id, nextOn }
    openAgent: null,
    codeApp: "antigravity",
    code: null, // { code, command, expires_at, expired }
    codeCopied: "",
  };

  let codeTimer = null;

  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[c]));

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function formatDay(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso || "");
    return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
  }

  function formatDayTime(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso || "");
    return `${formatDay(iso)}, ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function formatClock(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso || "");
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function appDisplay(slug) {
    return APP_LABELS[slug] || slug;
  }

  function getCsrf() {
    const el = document.querySelector('meta[name="antechamber-csrf"]');
    return el ? (el.getAttribute("content") || "") : "";
  }

  function getRoomsCommand() {
    const el = document.querySelector('meta[name="antechamber-rooms-command"]');
    return el ? (el.getAttribute("content") || "").trim() : "";
  }

  function getConnectCommand() {
    const el = document.querySelector('meta[name="antechamber-connect-command"]');
    return el ? (el.getAttribute("content") || "").trim() : "";
  }

  function getStatusCommand() {
    const el = document.querySelector('meta[name="antechamber-status-command"]');
    return el ? (el.getAttribute("content") || "").trim() : "";
  }

  function signedOutText(lead, tail) {
    const cmd = getRoomsCommand();
    return cmd ? `${lead} Run ${cmd} on this computer ${tail}` : `${lead} Open Rooms again from this computer's terminal.`;
  }

  function setCsrf(value) {
    let el = document.querySelector('meta[name="antechamber-csrf"]');
    if (!el) {
      el = document.createElement("meta");
      el.setAttribute("name", "antechamber-csrf");
      document.head.appendChild(el);
    }
    el.setAttribute("content", value || "");
  }

  function announce(msg) {
    st.status = msg || "";
    const el = document.getElementById("live-status");
    if (!el) return;
    if (st.status) {
      el.textContent = st.status;
      el.hidden = false;
    } else {
      el.textContent = "";
      el.hidden = true;
    }
  }

  async function api(method, path, body) {
    const headers = { "X-Antechamber-CSRF": getCsrf() };
    const opts = { method, credentials: "same-origin", headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (_err) {
      const e = new Error("network");
      e.kind = "network";
      throw e;
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (res.status === 401 || res.status === 403) {
      const e = new Error((data && data.error) || "unauthorized");
      e.kind = "auth";
      throw e;
    }
    if (res.status >= 500) {
      const e = new Error((data && data.error) || "engine error");
      e.kind = "network";
      throw e;
    }
    if (!res.ok) {
      const e = new Error((data && data.error) || "request failed");
      e.kind = "bad";
      throw e;
    }
    return data;
  }

  function extractFragmentToken() {
    const raw = (window.location.hash || "").replace(/^#/, "");
    if (!raw) return "";
    const params = new URLSearchParams(raw);
    return (params.get("t") || "").trim();
  }

  function clearFragment() {
    if (window.location.hash) {
      try {
        window.history.replaceState(null, "", window.location.pathname);
      } catch (_err) {
        window.location.hash = "";
      }
    }
  }

  async function exchangeToken(token) {
    let res;
    try {
      res = await fetch("/antechamber/rooms/page/session", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      });
    } catch (_err) {
      st.engineDown = true;
      st.loading = false;
      render();
      return false;
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (res.ok && data && typeof data.csrf === "string" && data.csrf) {
      setCsrf(data.csrf);
      return true;
    }
    if (res.status >= 500) {
      st.engineDown = true;
      st.loading = false;
      render();
      return false;
    }
    st.signedOut = true;
    st.signedOutMessage = signedOutText(
      "This sign-in link has expired or was already used.",
      "to open a new one."
    );
    st.loading = false;
    render();
    return false;
  }

  async function loadAll() {
    st.loading = true;
    st.engineDown = false;
    st.signedOut = false;
    render();
    try {
      const [roomsRes, agentsRes, shelvesRes, grantsRes, oldRes] = await Promise.all([
        api("GET", "/antechamber/rooms"),
        api("GET", "/antechamber/rooms/agents"),
        api("GET", "/antechamber/rooms/shelves"),
        api("GET", "/antechamber/rooms/grants"),
        api("GET", "/antechamber/rooms/old-names"),
      ]);
      st.rooms = Array.isArray(roomsRes.rooms) ? roomsRes.rooms : [];
      if (roomsRes.engine && typeof roomsRes.engine === "object") {
        st.engine = {
          location: roomsRes.engine.location || "local",
          computer_name: roomsRes.engine.computer_name || "",
          tunnel: Boolean(roomsRes.engine.tunnel),
          apps:
            Array.isArray(roomsRes.engine.apps) && roomsRes.engine.apps.length
              ? roomsRes.engine.apps
              : DEFAULT_APPS,
        };
      }
      st.agents = Array.isArray(agentsRes.agents) ? agentsRes.agents : [];
      st.shelves = Array.isArray(shelvesRes.shelves) ? shelvesRes.shelves : [];
      st.grants = Array.isArray(grantsRes.grants) ? grantsRes.grants : [];
      st.oldNames = Array.isArray(oldRes.names) ? oldRes.names : [];
      st.loading = false;
      render();
    } catch (err) {
      st.loading = false;
      if (err && err.kind === "auth") {
        st.signedOut = true;
        st.signedOutMessage = signedOutText(
          "Your Rooms session has ended or wasn't opened from the terminal.",
          "to open it."
        );
      } else {
        st.engineDown = true;
      }
      render();
    }
  }

  function stopCodeTimer() {
    if (codeTimer !== null) {
      window.clearInterval(codeTimer);
      codeTimer = null;
    }
  }

  function codeRemainingMs() {
    if (!st.code || !st.code.expires_at) return 0;
    return Date.parse(st.code.expires_at) - Date.now();
  }

  function startCodeTimer() {
    stopCodeTimer();
    if (!st.code || st.code.expired) return;
    codeTimer = window.setInterval(() => {
      if (!st.code) {
        stopCodeTimer();
        return;
      }
      if (codeRemainingMs() <= 0) {
        st.code.expired = true;
        stopCodeTimer();
        if (st.tab === "apps" && !st.engineDown && !st.signedOut) {
          renderApps();
        }
      }
    }, 15000);
  }

  function engineLine() {
    const where = st.engine.location === "cloud" ? "in the cloud" : "on this computer";
    const name = st.engine.computer_name ? ` (${st.engine.computer_name})` : "";
    const tunnel = st.engine.tunnel ? " · reached from outside through your tunnel" : "";
    return `Your engine: ${where}${name}${tunnel}.`;
  }

  function switchButton({ label, stateText, pressed, disabled, ariaLabel, attrs }) {
    return `<button type="button" class="switch-btn" aria-pressed="${pressed ? "true" : "false"}" aria-label="${esc(ariaLabel)}" ${disabled ? "disabled" : ""} ${attrs}>
      <span class="switch-track" aria-hidden="true"><span class="switch-thumb"></span></span>
      <span class="switch-text">${esc(label)}${stateText ? ` <span class="switch-state">${esc(stateText)}</span>` : ""}</span>
    </button>`;
  }

  function renderRoomCard(room) {
    const kindPill =
      room.kind === "remote"
        ? '<span class="pill pill-remote">remote</span>'
        : '<span class="pill">local</span>';
    const wherePill =
      room.kind === "remote"
        ? ""
        : `<span class="pill">${room.this_computer ? "this computer" : "another computer"}</span>`;
    const lastSeen = room.last_seen ? `Last seen ${formatDayTime(room.last_seen)}` : "Not seen yet";
    const metaParts = [];
    if (room.kind !== "remote" && room.computer_name) {
      metaParts.push(`Computer: ${esc(room.computer_name)}`);
    }
    metaParts.push(`Connected ${esc(formatDay(room.created))}`);
    metaParts.push(esc(lastSeen));

    const roomAgents = Array.isArray(room.agents) ? room.agents : [];
    const agentsMarkup = roomAgents.length
      ? roomAgents
          .map(
            (ag, i) =>
              `<span class="agent-item"><button type="button" class="btn-link" data-open-agent="${esc(ag.id)}">${esc(ag.name)}${
                ag.origin && ag.origin !== "owner" ? " (from a join)" : ""
              }</button>${i < roomAgents.length - 1 ? '<span aria-hidden="true">,</span>' : ""}</span>`
          )
          .join("")
      : "<span>none yet</span>";

    const isSharedKey = Boolean(room.shared_key) || roomAgents.length >= 2;
    const privConfirm = st.confirmPrivate && st.confirmPrivate.id === room.id ? st.confirmPrivate : null;
    const isCancelConfirm = st.confirmCancel === room.id;
    const lastOnHere =
      room.this_computer && st.rooms.filter((r) => r.this_computer).length === 1;
    const computerLabel =
      room.computer_name ||
      (room.this_computer ? st.engine.computer_name || "this computer" : "that computer");
    const cancelBodyHtml =
      `${esc(appDisplay(room.app))} will stop reaching your notes at once: no searching, no recall, no new notes from it. ` +
      `Notes it already wrote stay. To use it again, run <code class="code-inline">${esc(
        room.reconnect_command || ""
      )}</code> on ${esc(computerLabel)}; it gets a new key and you choose its agents again.` +
      (lastOnHere
        ? " This is the last app on this computer. The engine keeps running. To stop it, uninstall."
        : "");

    const privConfirmHtml = privConfirm
      ? `<div class="confirm-box" role="region" aria-label="Confirm private facts change">
          <p>${
            privConfirm.nextOn
              ? `Let <span class="highlight">${esc(room.name)}</span> see your private facts?`
              : `Stop letting <span class="highlight">${esc(room.name)}</span> see your private facts?`
          }</p>
          <p>${
            privConfirm.nextOn
              ? `${esc(room.name)} will see your private facts on its next call. Any room left off may see a sealed marker that says only "private", with nothing about what it holds.${
                  room.kind === "remote" ? " " + REMOTE_WARNING : ""
                }`
              : `${esc(room.name)} will stop seeing your private facts on its next call. It may see a sealed marker that says only "private", with nothing about what it holds.`
          }</p>
          <div class="btn-row">
            <button type="button" class="confirm-yes" data-private-yes="${esc(room.id)}" data-private-on="${
              privConfirm.nextOn ? "true" : "false"
            }" ${st.busy ? "disabled" : ""}>${privConfirm.nextOn ? "Switch on" : "Switch off"}</button>
            <button type="button" class="confirm-no" data-private-no="${esc(room.id)}" ${
              st.busy ? "disabled" : ""
            }>${privConfirm.nextOn ? "Keep it off" : "Keep it on"}</button>
          </div>
        </div>`
      : "";

    const cancelHtml = isCancelConfirm
      ? `<div class="confirm-box" role="region" aria-label="Confirm cancel key">
          <p>Cancel the key for <span class="highlight">${esc(room.name)}</span>?</p>
          <p>${cancelBodyHtml}</p>
          <div class="btn-row">
            <button type="button" class="confirm-yes" data-cancel-yes="${esc(room.id)}" ${
              st.busy ? "disabled" : ""
            }>Cancel key</button>
            <button type="button" class="confirm-no" data-cancel-no="${esc(room.id)}" ${
              st.busy ? "disabled" : ""
            }>Keep it</button>
          </div>
        </div>`
      : `<button type="button" class="btn btn-flush" data-cancel="${esc(room.id)}" ${
          st.busy ? "disabled" : ""
        }>Cancel key</button>`;

    return `<section class="panel" aria-labelledby="room-title-${esc(room.id)}">
      <div class="card-head">
        <h2 id="room-title-${esc(room.id)}" class="panel-heading">${esc(room.name)}</h2>
        ${kindPill}${wherePill}
      </div>
      <p class="meta">${metaParts.join(" · ")}</p>
      ${room.kind === "remote" ? `<p class="meta">${esc(REMOTE_WARNING)}</p>` : ""}
      <div class="agents-line"><span>Agents:</span>${agentsMarkup}</div>
      ${isSharedKey ? `<p class="meta">${esc(SHARED_KEY_LINE)}</p>` : ""}
      <div>
        ${switchButton({
          label: "Private facts:",
          stateText: room.private ? "On" : "Off",
          pressed: Boolean(room.private),
          disabled: st.busy,
          ariaLabel: `${room.name}: may see private facts`,
          attrs: `data-toggle-private="${esc(room.id)}"`,
        })}
      </div>
      ${privConfirmHtml}
      ${cancelHtml}
    </section>`;
  }

  function renderOldNamesPanel() {
    if (!st.oldNames.length) return "";
    return `<section class="panel" aria-labelledby="old-names-heading">
      <h2 id="old-names-heading" class="panel-heading">From your old list, not connected</h2>
      <p class="meta">These typed names came from an earlier Allowed rooms list. They grant no access.</p>
      <ul class="old-names-list">
        ${st.oldNames.map((n) => `<li class="old-name-item">${esc(n)}</li>`).join("")}
      </ul>
      <button type="button" class="btn btn-flush" data-clear-old-names ${st.busy ? "disabled" : ""}>Clear</button>
    </section>`;
  }

  function renderAddComputerPanel() {
    const apps = st.engine.apps || DEFAULT_APPS;
    if (st.code && !st.code.expired && codeRemainingMs() <= 0) {
      st.code.expired = true;
      stopCodeTimer();
    }
    let inner;
    if (!st.code) {
      inner = `<label class="field-row">
          <span>App on the other computer</span>
          <select aria-label="App on the other computer" class="control" data-code-app>
            ${apps
              .map(
                (a) =>
                  `<option value="${esc(a.slug)}" ${a.slug === st.codeApp ? "selected" : ""}>${esc(
                    a.name
                  )}</option>`
              )
              .join("")}
          </select>
        </label>
        <button type="button" class="btn btn-flush" data-make-code ${
          st.busy ? "disabled" : ""
        }>Make a code</button>`;
    } else if (st.code.expired) {
      inner = `<p class="meta"><s class="code-inline">${esc(st.code.code)}</s></p>
        <p class="body-text">This code has expired. Make a new code.</p>
        <label class="field-row">
          <span>App on the other computer</span>
          <select aria-label="App on the other computer" class="control" data-code-app>
            ${apps
              .map(
                (a) =>
                  `<option value="${esc(a.slug)}" ${a.slug === st.codeApp ? "selected" : ""}>${esc(
                    a.name
                  )}</option>`
              )
              .join("")}
          </select>
        </label>
        <button type="button" class="btn btn-flush" data-make-code ${
          st.busy ? "disabled" : ""
        }>Make a new code</button>`;
    } else {
      inner = `<p class="body-text">One-time code: <strong class="code-inline">${esc(
        st.code.code
      )}</strong></p>
        <p class="body-text">On the other computer, after installing the plugin, run:</p>
        <pre class="control code-block">${esc(st.code.command)}</pre>
        <p class="body-text">This code works once and expires at <strong>${esc(
          formatClock(st.code.expires_at)
        )} today</strong> (15 minutes). It lets one app join your engine. It can't see your private facts until you switch it on.</p>
        ${st.codeCopied ? `<p role="status" class="meta">${esc(st.codeCopied)}</p>` : ""}
        <div class="btn-row">
          <button type="button" class="btn" data-copy-cmd>Copy command</button>
          <button type="button" class="btn" data-make-code ${
            st.busy ? "disabled" : ""
          }>Make a new code</button>
        </div>`;
    }
    return `<section class="panel" aria-labelledby="add-computer-heading">
      <h2 id="add-computer-heading" class="panel-heading">Add a second computer</h2>
      ${inner}
    </section>`;
  }

  function renderApps() {
    const el = document.getElementById("panel-apps");
    if (!el) return;
    const connectCmd = getConnectCommand();
    const connectHint = connectCmd
      ? `Install the plugin in Claude Code, Codex or Antigravity, then connect it once in a terminal with <code class="code-inline">${esc(connectCmd)}</code> (or codex, antigravity).`
      : "Install the plugin in Claude Code, Codex or Antigravity, then run connect once in a terminal.";
    const roomsMarkup = st.rooms.length
      ? st.rooms.map(renderRoomCard).join("")
      : `<section class="panel">
          <p class="strong-text">No rooms are connected.</p>
          <p class="meta">A room is an app that can reach your notes. ${connectHint} To add an app on another computer, make a code below.</p>
        </section>`;
    el.innerHTML = `
      <div class="view-stack">
        <p class="meta">${esc(engineLine())}</p>
        <p class="meta">${esc(SEALED_MARKER_LINE)}</p>
      </div>
      ${roomsMarkup}
      ${renderOldNamesPanel()}
      ${renderAddComputerPanel()}`;
  }

  function renderAgents() {
    const el = document.getElementById("panel-agents");
    if (!el) return;
    const roomName = (id) => {
      const found = st.rooms.find((r) => r.id === id);
      return found ? found.name : id;
    };
    const countLabel = (n) => (n === 1 ? "1 app" : `${n} apps`);
    const grantsFor = (agentId) =>
      st.grants.filter((g) => g.reader === agentId).map((g) => g.of);

    const rows = st.agents
      .map((ag) => {
        const open = st.openAgent === ag.id;
        const fromJoin = ag.origin && ag.origin !== "owner";
        const roomIds = Array.isArray(ag.rooms) ? ag.rooms : [];
        const mayRead = grantsFor(ag.id);
        const others = st.agents.filter((o) => o.id !== ag.id);
        const grantsHtml = others.length
          ? `<div class="grants-list">${others
              .map((o) => {
                const on = mayRead.includes(o.id);
                const tag = o.origin && o.origin !== "owner" ? " (from a join)" : "";
                return switchButton({
                  label: `${o.name}${tag}`,
                  stateText: o.id,
                  pressed: on,
                  disabled: st.busy,
                  ariaLabel: `${ag.name} may read ${o.name} ${o.id}`,
                  attrs: `data-grant-reader="${esc(ag.id)}" data-grant-of="${esc(o.id)}"`,
                });
              })
              .join("")}</div>`
          : '<p class="meta">No other agents yet.</p>';

        return `<li class="agent-card">
          <div class="agent-summary">
            <span class="agent-name" title="${esc(ag.name)}">${esc(ag.name)}</span>
            ${fromJoin ? '<span class="pill pill-faint">from a join</span>' : ""}
            <span class="meta agent-count">${esc(countLabel(roomIds.length))}</span>
            <button type="button" class="chevron-btn" data-expand-agent="${esc(ag.id)}" aria-expanded="${
              open ? "true" : "false"
            }" aria-controls="agent-details-${esc(ag.id)}" aria-label="Details for ${esc(
              ag.name
            )} ${esc(ag.id)}">
              <span class="chevron-icon" aria-hidden="true">▾</span>
            </button>
          </div>
          <div id="agent-details-${esc(ag.id)}" class="agent-details" ${open ? "" : "hidden"}>
            <button type="button" class="mono-btn" data-copy-id="${esc(
              ag.id
            )}" aria-label="Copy id ${esc(ag.id)}" title="Copy id">${esc(ag.id)}</button>
            <p class="meta">Apps: ${
              roomIds.length ? roomIds.map((id) => esc(roomName(id))).join(", ") : "none"
            }</p>
            ${
              fromJoin
                ? `<p class="meta">Came in with a one-time code, so it stays apart from your own agents until you make it yours.</p>
                   <button type="button" class="btn btn-flush" data-make-mine="${esc(ag.id)}" ${
                     st.busy ? "disabled" : ""
                   }>Make this mine</button>`
                : ""
            }
            <fieldset class="grants-fieldset">
              <legend class="grants-legend">May read${
                mayRead.length ? "" : ' <span class="faint">· Only its own</span>'
              }</legend>
              <p class="meta">Their own sessions on siloed shelves. One-way: they do not read this one back.</p>
              ${grantsHtml}
            </fieldset>
          </div>
        </li>`;
      })
      .join("");

    el.innerHTML = `<section class="panel" aria-label="Agents">
      <p class="meta">Who speaks in your apps. Two can share a name; the id tells them apart.</p>
      ${
        st.agents.length
          ? `<ul class="agents-grid">${rows}</ul>`
          : '<p class="meta">No agents yet.</p>'
      }
    </section>`;
  }

  function renderShelves() {
    const el = document.getElementById("panel-shelves");
    if (!el) return;
    const rows = st.shelves
      .map((sh) => {
        const journal = Boolean(sh.journal);
        return `<li class="shelf-row">
          <a class="shelf-text shelf-open" href="${READER_PAGE}?shelf=${encodeURIComponent(sh.name)}">
            <span class="shelf-name">${esc(sh.label || sh.name)}${
              journal ? ' <span class="meta">· always per agent</span>' : ""
            }</span>
            ${sh.label ? `<span class="shelf-id">${esc(sh.name)}</span>` : ""}
            ${sh.about ? `<span class="meta">${esc(sh.about)}</span>` : ""}
            <span class="shelf-cue">Open</span>
          </a>
          ${switchButton({
            label: "Siloed",
            stateText: sh.siloed ? "On" : "Off",
            pressed: Boolean(sh.siloed),
            disabled: st.busy || journal,
            ariaLabel: `${sh.name}: siloed`,
            attrs: `data-toggle-shelf="${esc(sh.name)}"`,
          })}
        </li>`;
      })
      .join("");

    el.innerHTML = `<section class="panel" aria-label="Shelves">
      <p class="meta">Siloed off: every agent reads the shelf together. Siloed on: each agent reads only its own sessions on it.</p>
      ${
        st.shelves.length
          ? `<ul class="shelves-list">${rows}</ul>`
          : '<p class="meta">No shelves are configured.</p>'
      }
    </section>`;
  }

  function renderStatePanel() {
    const panel = document.getElementById("state-panel");
    const tablist = document.getElementById("view-tabs");
    const panels = {
      apps: document.getElementById("panel-apps"),
      agents: document.getElementById("panel-agents"),
      shelves: document.getElementById("panel-shelves"),
    };

    if (st.loading) {
      panel.hidden = false;
      panel.innerHTML = '<section class="panel"><p class="meta">Loading rooms…</p></section>';
      Object.values(panels).forEach((p) => {
        p.hidden = true;
      });
      return true;
    }

    if (st.engineDown) {
      const statusCmd = getStatusCommand();
      const statusLine = statusCmd
        ? `<code class="code-inline">${esc(statusCmd)}</code>`
        : '<code class="code-inline">antechamber engine status</code>';
      panel.hidden = false;
      panel.innerHTML = `<section class="panel">
        <p role="alert" class="meta">Your engine is not answering, so rooms can't be shown or changed. On the computer that runs it, run ${statusLine} to see why.</p>
        <button type="button" class="btn btn-flush" data-retry>Try again</button>
      </section>`;
      Object.values(panels).forEach((p) => {
        p.hidden = true;
      });
      if (tablist) tablist.hidden = false;
      return true;
    }

    if (st.signedOut) {
      panel.hidden = false;
      panel.innerHTML = `<section class="panel">
        <p role="alert" class="meta">${esc(
          st.signedOutMessage || signedOutText("Your Rooms session has ended.", "to open it.")
        )}</p>
      </section>`;
      Object.values(panels).forEach((p) => {
        p.hidden = true;
      });
      return true;
    }

    panel.hidden = true;
    panel.innerHTML = "";
    return false;
  }

  function syncTabs() {
    const tabs = document.querySelectorAll('#view-tabs [role="tab"]');
    tabs.forEach((btn) => {
      const selected = btn.dataset.tab === st.tab;
      btn.setAttribute("aria-selected", selected ? "true" : "false");
      btn.setAttribute("tabindex", selected ? "0" : "-1");
    });
    ["apps", "agents", "shelves"].forEach((name) => {
      const panel = document.getElementById(`panel-${name}`);
      if (panel) panel.hidden = st.tab !== name;
    });
  }

  function render() {
    if (renderStatePanel()) return;
    syncTabs();
    renderApps();
    renderAgents();
    renderShelves();
  }

  function selectTab(name, focusTab) {
    if (!["apps", "agents", "shelves"].includes(name)) return;
    st.tab = name;
    render();
    if (focusTab) {
      const btn = document.getElementById(`tab-${name}`);
      if (btn) btn.focus();
    }
  }

  function focusSelector(sel) {
    const el = document.querySelector(sel);
    if (el) el.focus();
  }

  function handleActionError(err) {
    if (err && err.kind === "auth") {
      st.signedOut = true;
      st.signedOutMessage = signedOutText("Your Rooms session has ended.", "to open it again.");
      render();
    } else if (err && err.kind === "network") {
      st.engineDown = true;
      render();
    } else {
      announce((err && err.message) || "Something went wrong.");
      render();
    }
  }

  async function copyText(text, message, restoreSelector) {
    const finish = () => {
      announce(message);
      if (restoreSelector) focusSelector(restoreSelector);
    };
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
      } catch (_err) {
        // Fallback below if clipboard API is denied
      }
      finish();
      return;
    }
    finish();
  }

  document.addEventListener("keydown", (e) => {
    const tab = e.target.closest('#view-tabs [role="tab"]');
    if (!tab) return;
    const order = ["apps", "agents", "shelves"];
    const idx = order.indexOf(tab.dataset.tab);
    if (idx < 0) return;
    if (e.key === "ArrowRight") {
      e.preventDefault();
      selectTab(order[(idx + 1) % order.length], true);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      selectTab(order[(idx - 1 + order.length) % order.length], true);
    } else if (e.key === "Home") {
      e.preventDefault();
      selectTab(order[0], true);
    } else if (e.key === "End") {
      e.preventDefault();
      selectTab(order[order.length - 1], true);
    }
  });

  document.addEventListener("change", (e) => {
    if ("codeApp" in e.target.dataset) {
      st.codeApp = e.target.value;
    }
  });

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const d = btn.dataset;

    if ("tab" in d) {
      selectTab(d.tab, false);
      return;
    }
    if ("retry" in d) {
      await loadAll();
      return;
    }
    if ("openAgent" in d) {
      st.openAgent = d.openAgent;
      st.tab = "agents";
      render();
      const target = document.querySelector(`[data-expand-agent="${CSS.escape(d.openAgent)}"]`);
      if (target) {
        target.focus();
        if (typeof target.scrollIntoView === "function") target.scrollIntoView({ block: "nearest" });
      }
      return;
    }
    if ("togglePrivate" in d) {
      const room = st.rooms.find((r) => r.id === d.togglePrivate);
      if (!room) return;
      st.confirmCancel = null;
      st.confirmPrivate = { id: room.id, nextOn: !room.private };
      announce("");
      render();
      focusSelector(`[data-private-yes="${CSS.escape(room.id)}"]`);
      return;
    }
    if ("privateNo" in d) {
      const rid = d.privateNo;
      st.confirmPrivate = null;
      render();
      focusSelector(`[data-toggle-private="${CSS.escape(rid)}"]`);
      return;
    }
    if ("privateYes" in d) {
      const rid = d.privateYes;
      const nextOn = d.privateOn === "true";
      const room = st.rooms.find((r) => r.id === rid);
      st.busy = true;
      render();
      try {
        const updated = await api("POST", "/antechamber/rooms/private", { id: rid, on: nextOn });
        st.rooms = st.rooms.map((r) => (r.id === rid ? { ...r, private: Boolean(updated.private) } : r));
        st.confirmPrivate = null;
        announce(
          `Private facts switched ${updated.private ? "on" : "off"} for ${
            (room && room.name) || rid
          }.`
        );
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      focusSelector(`[data-toggle-private="${CSS.escape(rid)}"]`);
      return;
    }
    if ("cancel" in d) {
      st.confirmPrivate = null;
      st.confirmCancel = d.cancel;
      announce("");
      render();
      focusSelector(`[data-cancel-yes="${CSS.escape(d.cancel)}"]`);
      return;
    }
    if ("cancelNo" in d) {
      const rid = d.cancelNo;
      st.confirmCancel = null;
      render();
      focusSelector(`[data-cancel="${CSS.escape(rid)}"]`);
      return;
    }
    if ("cancelYes" in d) {
      const rid = d.cancelYes;
      const room = st.rooms.find((r) => r.id === rid);
      st.busy = true;
      render();
      try {
        await api("POST", "/antechamber/rooms/cancel", { id: rid });
        st.confirmCancel = null;
        const [roomsRes, agentsRes] = await Promise.all([
          api("GET", "/antechamber/rooms"),
          api("GET", "/antechamber/rooms/agents"),
        ]);
        st.rooms = Array.isArray(roomsRes.rooms) ? roomsRes.rooms : [];
        st.agents = Array.isArray(agentsRes.agents) ? agentsRes.agents : [];
        announce(`Key cancelled for ${(room && room.name) || rid}.`);
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      return;
    }
    if ("clearOldNames" in d) {
      st.busy = true;
      render();
      try {
        await api("POST", "/antechamber/rooms/old-names/clear", {});
        st.oldNames = [];
        announce("Old names cleared.");
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      return;
    }
    if ("makeCode" in d) {
      st.busy = true;
      st.codeCopied = "";
      render();
      try {
        const made = await api("POST", "/antechamber/rooms/code", { app: st.codeApp });
        st.code = {
          code: made.code,
          command: String(made.command || "").trim(),
          expires_at: made.expires_at,
          expired: false,
        };
        startCodeTimer();
        announce("One-time code created.");
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      focusSelector("[data-copy-cmd]");
      return;
    }
    if ("copyCmd" in d && st.code) {
      st.codeCopied = "Command copied.";
      renderApps();
      await copyText(st.code.command, "Command copied.", "[data-copy-cmd]");
      return;
    }
    if ("expandAgent" in d) {
      const aid = d.expandAgent;
      st.openAgent = st.openAgent === aid ? null : aid;
      render();
      focusSelector(`[data-expand-agent="${CSS.escape(aid)}"]`);
      return;
    }
    if ("copyId" in d) {
      const aid = d.copyId;
      await copyText(aid, "Id copied.", `[data-copy-id="${CSS.escape(aid)}"]`);
      return;
    }
    if ("makeMine" in d) {
      const aid = d.makeMine;
      st.busy = true;
      render();
      try {
        const res = await api("POST", "/antechamber/rooms/agents/promote", { id: aid });
        const [roomsRes, agentsRes] = await Promise.all([
          api("GET", "/antechamber/rooms"),
          api("GET", "/antechamber/rooms/agents"),
        ]);
        st.rooms = Array.isArray(roomsRes.rooms) ? roomsRes.rooms : [];
        st.agents = Array.isArray(agentsRes.agents) ? agentsRes.agents : [];
        announce(`${res.name} (${res.id}) is now one of yours. It keeps its own id.`);
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      focusSelector(`[data-expand-agent="${CSS.escape(aid)}"]`);
      return;
    }
    if ("grantReader" in d && "grantOf" in d) {
      const reader = d.grantReader;
      const of = d.grantOf;
      const on = btn.getAttribute("aria-pressed") !== "true";
      st.busy = true;
      render();
      try {
        await api("POST", "/antechamber/rooms/grants", { reader, of, on });
        const grantsRes = await api("GET", "/antechamber/rooms/grants");
        st.grants = Array.isArray(grantsRes.grants) ? grantsRes.grants : [];
        announce(on ? "Reading access granted." : "Reading access removed.");
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      focusSelector(`[data-grant-reader="${CSS.escape(reader)}"][data-grant-of="${CSS.escape(of)}"]`);
      return;
    }
    if ("toggleShelf" in d) {
      const name = d.toggleShelf;
      const on = btn.getAttribute("aria-pressed") !== "true";
      st.busy = true;
      render();
      try {
        const updated = await api("POST", "/antechamber/rooms/shelves/siloed", { name, on });
        st.shelves = st.shelves.map((s) => (s.name === name ? { ...s, siloed: Boolean(updated.siloed) } : s));
        announce(`${name}: siloed ${updated.siloed ? "on" : "off"}.`);
      } catch (err) {
        st.busy = false;
        handleActionError(err);
        return;
      }
      st.busy = false;
      render();
      focusSelector(`[data-toggle-shelf="${CSS.escape(name)}"]`);
    }
  });

  // Where the reader was headed when it found no session: go back there once, right after signing in.
  function readerReturn() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(RETURN_KEY) || "null");
      window.localStorage.removeItem(RETURN_KEY);
      if (saved && String(saved.query).startsWith("?") && Date.now() - saved.at < 15 * 60 * 1000) {
        return saved.query;
      }
    } catch (_err) {
      // storage is off: stay on this page
    }
    return "";
  }

  async function init() {
    const token = extractFragmentToken();
    clearFragment();
    if (token) {
      const ok = await exchangeToken(token);
      if (!ok) return;
      const back = readerReturn();
      if (back) {
        window.location.replace(READER_PAGE + back);
        return;
      }
    }
    await loadAll();
  }

  init();
})();
