let managerReady = false,
  searching = false,
  saving = 0;
let kinds = {},
  shown = "all",
  visible = [],
  lastBlocked = new Set(),
  offList = [];
let hits = null,
  hitsFor = "",
  hitsEnd = false;
const savedProfiles = new Map(),
  picked = new Set();

function setupManagement(config) {
  managerReady = true;
  kinds = config.kinds;
  lastBlocked = new Set(config.lastBlocked);
  for (const [id, first] of [
    ["addKind", "Category (optional)"],
    ["bulkKind", "Move to…"],
  ]) {
    el(id).replaceChildren(
      new Option(first, ""),
      ...Object.entries(kinds).map(([k, label]) => new Option(label, k)),
    );
  }
  el("mainNav").hidden = false;
  blockedHandles = new Set(config.blocked);
  el("openPublish").hidden = !config.publisher;
  takeState(config);
}

function takeState(state) {
  savedProfiles.clear();
  for (const p of state.profiles) savedProfiles.set(p.handle, p);
  for (const h of picked) if (!savedProfiles.has(h)) picked.delete(h);
  offList = state.off;
  el("undoChange").hidden = !state.canUndo;
  countLeft();
  if (!el("management").hidden) renderList();
}

function showManager(open) {
  if (!managerReady) return;
  clearCopy();
  el("blockerTab").setAttribute("aria-pressed", String(!open));
  el("managementTab").setAttribute("aria-pressed", String(open));
  const run = !!window.requested && window.requested.op !== "signin";
  el("start").hidden = open || run;
  el("work").hidden = open || !run;
  el("management").hidden = !open;
  if (open) {
    renderList();
    if (matchMedia("(pointer:fine)").matches) el("seek").focus({ preventScroll: true });
  }
}

const plural = (n, word) => n + " " + word + (n === 1 ? "" : "s");
const some = (list) =>
  list.slice(0, 3).join(", ") + (list.length > 3 ? " and " + (list.length - 3) + " more" : "");

function notice(message = "", kind = "", ...actions) {
  el("managerStatus").textContent = message;
  el("managerNotice").className = kind;
  el("noticeActions").replaceChildren(
    ...actions.map(([label, act]) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.onclick = act;
      return b;
    }),
  );
}

let queue = Promise.resolve();
function sendChange(payload) {
  const turn = queue.then(async () => {
    saving++;
    el("management").classList.add("saving");
    try {
      const data = await window.manageProfiles(payload);
      if (data.error) {
        notice(data.error, "error");
        renderList();
        return null;
      }
      if (data.profiles) takeState(data);
      return data;
    } catch {
      notice("That did not save. Try again.", "error");
      renderList();
      return null;
    } finally {
      saving--;
      el("management").classList.toggle("saving", saving > 0);
    }
  });
  queue = turn.catch(() => {});
  return turn;
}

const groupsOf = (p) => ["all", p.kind, ...(p.mine ? ["mine"] : [])];

function renderChips() {
  const count = {};
  for (const p of savedProfiles.values())
    for (const g of groupsOf(p)) count[g] = (count[g] || 0) + 1;
  const labels = { all: "All", ...kinds, mine: "Added by you" };
  el("chips").replaceChildren(
    ...Object.entries(labels)
      .filter(([k]) => count[k] || k !== "other")
      .map(([k, label]) => {
        const b = document.createElement("button"),
          n = document.createElement("b");
        b.type = "button";
        b.dataset.kind = k;
        b.setAttribute("aria-pressed", String(shown === k));
        n.textContent = count[k] || 0;
        b.append(label + " ", n);
        b.onclick = () => {
          shown = k;
          picked.clear();
          renderList();
          el("profileList").scrollTop = 0;
        };
        return b;
      }),
  );
}

function cell(name, ...content) {
  const c = document.createElement("div");
  c.className = name;
  c.append(...content);
  return c;
}

function chooser(label, value, options, change) {
  const s = document.createElement("select");
  s.setAttribute("aria-label", label);
  s.add(new Option(options[value], value));
  const fill = () => {
    if (s.length === 1)
      for (const [k, text] of Object.entries(options)) if (k !== value) s.add(new Option(text, k));
  };
  s.onpointerdown = fill;
  s.onfocus = fill;
  s.onchange = () => change(s.value);
  return s;
}

function rowFor(p) {
  const row = document.createElement("div");
  row.className = "profileRow";
  row.dataset.handle = p.handle;
  const tick = document.createElement("input");
  tick.type = "checkbox";
  tick.checked = picked.has(p.handle);
  tick.setAttribute("aria-label", "Tick @" + p.handle);
  tick.onchange = () => {
    tick.checked ? picked.add(p.handle) : picked.delete(p.handle);
    renderBulk();
  };
  const link = document.createElement("a");
  link.href = "https://www.tiktok.com/@" + p.handle;
  link.textContent = "@" + p.handle;
  link.target = "_blank";
  link.rel = "noreferrer";
  const name = document.createElement("strong");
  name.textContent = p.name && p.name !== "@" + p.handle ? p.name : "@" + p.handle;
  name.title = name.textContent;
  const why = cell("why", p.reason || "");
  why.title = p.reason || "";
  const state = cell("state");
  if (lastBlocked.has(p.handle)) {
    state.textContent = "Blocked";
    state.classList.add("good");
    state.title = "On the account you used last";
  } else if (p.unticked) {
    state.textContent = "No blue tick";
    state.classList.add("warn");
    state.title = "Runs skip this one unless you say otherwise";
  }
  const act = cell("act");
  const button = (label, kind, go) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.className = kind;
    b.setAttribute("aria-label", label + " @" + p.handle);
    b.onclick = go;
    act.append(b);
  };
  if (p.unticked) button("Block anyway", "quiet", () => add("@" + p.handle));
  button("Remove", "removeProfile", () => removeAll([p.handle]));
  row.append(
    cell("tick", tick),
    cell("who", name, link),
    cell(
      "kind",
      chooser("Category of @" + p.handle, p.kind, kinds, (kind) =>
        sendChange({ action: "change", handles: [p.handle], kind }).then(
          (d) => d && notice("@" + p.handle + " moved to " + kinds[kind] + ".", "success"),
        ),
      ),
    ),
    cell(
      "level",
      chooser(
        "Block for @" + p.handle,
        p.optional ? "optional" : "full",
        { full: "Full block", optional: "Outside company" },
        (level) => sendChange({ action: "change", handles: [p.handle], level }),
      ),
    ),
    why,
    state,
    act,
  );
  return row;
}

function renderList() {
  renderChips();
  const term = el("filter").value.toLowerCase().trim().replace(/^@/, "");
  const list = el("profileList"),
    scroll = list.scrollTop;
  el("finder").hidden = !!hits;
  if (hits) {
    showHits();
    list.scrollTop = scroll;
    return;
  }
  visible = [...savedProfiles.values()].filter(
    (p) =>
      groupsOf(p).includes(shown) &&
      (!term ||
        p.handle.includes(term) ||
        p.name.toLowerCase().includes(term) ||
        (p.reason || "").toLowerCase().includes(term)),
  );
  if (visible.length) list.replaceChildren(...visible.map(rowFor));
  else {
    const box = cell(
      "nobody",
      term ? "Nobody on the list matches “" + el("filter").value.trim() + "”." : "Nobody here yet.",
    );
    if (term) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = "Find it on TikTok";
      b.onclick = () => {
        el("seek").value = el("filter").value.trim();
        find(el("seek").value);
      };
      box.append(b);
    }
    list.replaceChildren(box);
  }
  list.scrollTop = scroll;
  renderBulk();
}

function renderBulk() {
  const here = visible.map((p) => p.handle),
    on = here.filter((h) => picked.has(h));
  for (const h of [...picked]) if (!here.includes(h)) picked.delete(h);
  el("bulk").hidden = !!hits;
  el("pickAll").checked = !!on.length && on.length === here.length;
  el("pickAll").indeterminate = !!on.length && on.length < here.length;
  el("rowCount").textContent = on.length
    ? on.length + " of " + here.length + " ticked"
    : plural(here.length, "account");
  el("bulkActions").hidden = !on.length;
  el("bulkRemove").textContent = "Remove " + on.length;
}

async function removeAll(handles) {
  const here = el("profileList").scrollTop,
    going = new Set(handles);
  for (const row of [...el("profileList").children])
    if (going.has(row.dataset.handle)) row.remove();
  for (const h of handles) savedProfiles.delete(h);
  visible = visible.filter((p) => !going.has(p.handle));
  renderChips();
  renderBulk();
  el("profileList").scrollTop = here;
  if (!(await sendChange({ action: "remove", handles }))) return;
  const still = handles.filter((h) => lastBlocked.has(h)),
    all = offList.filter((h) => lastBlocked.has(h));
  const what =
    handles.length === 1
      ? "@" + handles[0] + " is off the list."
      : handles.length + " are off the list.";
  if (!still.length) {
    notice(what, "success");
    return;
  }
  const actions = [
    [
      "Unblock " + (still.length === 1 ? "it" : "those " + still.length) + " too",
      () => unblock(still),
    ],
  ];
  if (all.length > still.length)
    actions.push(["Unblock all " + all.length + " you have removed", () => unblock(all)]);
  notice(
    what +
      " " +
      (handles.length === 1
        ? "It stays blocked on TikTok."
        : still.length + " of them stay blocked on TikTok."),
    "success",
    ...actions,
  );
}
function unblock(handles) {
  if (window.requested) {
    notice("Wait for this run to finish, then unblock.", "error", [
      plural(handles.length, "account") + " to unblock",
      () => unblock(handles),
    ]);
    return;
  }
  showManager(false);
  choose(2, handles);
}

async function add(text, names, ticks) {
  const data = await sendChange({
    action: "add",
    text,
    names,
    ticks,
    kind: el("addKind").value,
    reason: el("addReason").value,
  });
  if (!data) return false;
  const parts = [];
  if (data.added.length)
    parts.push(
      data.added.length === 1
        ? "Added @" + data.added[0] + "."
        : "Added " + data.added.length + " accounts.",
    );
  if (data.there.length)
    parts.push(
      data.added.length || data.there.length > 1
        ? data.there.length + " already on the list."
        : "@" + data.there[0] + " is already on the list.",
    );
  if (data.refused.length)
    parts.push("Can't be added: " + some(data.refused.map((h) => "@" + h)) + ".");
  if (data.unread.length)
    parts.push(
      plural(data.unread.length, "line") +
        " had no handle and " +
        (data.unread.length === 1 ? "is" : "are") +
        " still in the box: " +
        some(data.unread) +
        ".",
    );
  const actions = [];
  if (data.words.length) {
    parts.push(
      plural(data.words.length, "plain word") + " might be handles: " + some(data.words) + ".",
    );
    actions.push([
      "Add " + (data.words.length === 1 ? "it" : "them") + " too",
      () => add(data.words.map((w) => "@" + w).join("\n")),
    ]);
  }
  if (data.unread.length === 1)
    actions.push([
      "Find it on TikTok",
      () => {
        el("seek").value = data.unread[0];
        find(data.unread[0]);
      },
    ]);
  if (window.requested && data.added.length) parts.push("They go in the next run.");
  notice(parts.join(" "), data.added.length ? "success" : "", ...actions);
  return data;
}

let pendingSearch = "";
async function find(query) {
  query = query.trim();
  if (searching) return;
  if (!query) {
    notice("Type a name to search TikTok for.", "error");
    el("seek").focus();
    return;
  }
  searching = true;
  el("seekButton").disabled = true;
  notice("Searching TikTok for “" + query + "”…");
  const data = await askTikTok({ action: "find", query });
  searching = false;
  el("seekButton").disabled = false;
  if (!data) return;
  if (data.signIn) {
    pendingSearch = query;
    if (window.requested)
      notice("A run is still signing in. Search again once it has started.", "error");
    else notice(data.signIn, "error", ["Sign in to TikTok", signInToSearch]);
    return;
  }
  hits = data.hits;
  hitsFor = query;
  hitsEnd = !hits.length;
  notice(hits.length ? "" : "TikTok found nobody called “" + query + "”.");
  renderList();
  el("profileList").scrollTop = 0;
}
async function askTikTok(payload) {
  try {
    const data = await window.manageProfiles(payload);
    if (data.error) {
      notice(data.error, "error");
      return null;
    }
    return data;
  } catch {
    notice("The search did not work. Try again.", "error");
    return null;
  }
}
async function moreHits(button) {
  if (searching) return;
  searching = true;
  button.disabled = true;
  button.textContent = "Loading more…";
  const data = await askTikTok({ action: "more" });
  searching = false;
  if (!hits) return;
  if (data) {
    hits.push(...data.hits);
    hitsEnd = !data.hits.length;
  }
  renderList();
}
function signInToSearch() {
  if (window.requested) return;
  window.cancelled = false;
  window.requested = { op: "signin" };
  notice("Sign in on the TikTok tab. You come back here by yourself.", "", [
    "Cancel",
    () => {
      window.cancelled = true;
    },
  ]);
}
function signedIn(answer) {
  window.requested = null;
  window.cancelled = false;
  if (answer.error) {
    notice(answer.error, "error", ["Try again", signInToSearch]);
    return;
  }
  el("signOut").hidden = false;
  el("signState").textContent = "Signed in as @" + answer.handle + ".";
  lastBlocked = new Set(answer.blocked);
  setBlocked(answer.blocked);
  renderList();
  if (pendingSearch) find(pendingSearch);
  pendingSearch = "";
}
let searchWanted = false;
function takeSearchWanted() {
  const w = searchWanted;
  searchWanted = false;
  return w;
}
function searchNeeds(yes) {
  searchWanted = false;
  if (yes)
    notice("TikTok wants a quick check from you before it shows the results.", "error", [
      "Do the check",
      () => {
        searchWanted = true;
      },
    ]);
  else notice("Reading the results…");
}
function leaveHits() {
  if (!hits) return;
  hits = null;
  window.manageProfiles({ action: "close" }).catch(() => {});
  renderList();
}
function hitRow(h) {
  const row = document.createElement("div"),
    b = document.createElement("button"),
    name = document.createElement("strong"),
    link = document.createElement("a");
  const there = savedProfiles.has(h.handle),
    state = cell("state");
  row.className = "profileRow hit";
  row.dataset.handle = h.handle;
  const face = document.createElement(h.picture ? "img" : "i");
  face.className = "face";
  if (h.picture) {
    face.src = h.picture;
    face.alt = "";
  } else face.textContent = (h.name || h.handle)[0].toUpperCase();
  name.textContent = h.name || "@" + h.handle;
  if (h.tick) {
    const t = document.createElement("span");
    t.className = "blueTick";
    t.textContent = "✓";
    t.title = "Blue tick";
    t.setAttribute("aria-label", "Blue tick");
    name.append(t);
  }
  link.href = "https://www.tiktok.com/@" + h.handle;
  link.textContent = "@" + h.handle;
  link.target = "_blank";
  link.rel = "noreferrer";
  if (lastBlocked.has(h.handle)) {
    state.textContent = "Blocked";
    state.classList.add("good");
  }
  b.type = "button";
  b.textContent = there ? "On the list" : "Add";
  b.disabled = there;
  b.className = "putBack";
  b.setAttribute("aria-label", (there ? "On the list" : "Add") + " @" + h.handle);
  b.onclick = () => {
    b.disabled = true;
    add("@" + h.handle, { [h.handle]: h.name }, h.tick ? [h.handle] : []);
  };
  row.append(
    face,
    cell("who", name, link),
    cell("fans", h.followers ? h.followers + " followers" : ""),
    state,
    cell("act", b),
  );
  return row;
}
function showHits() {
  const back = document.createElement("button");
  back.type = "button";
  back.textContent = "Back to my list";
  back.onclick = () => {
    notice();
    leaveHits();
  };
  const title = document.createElement("strong");
  title.textContent = "On TikTok: “" + hitsFor + "”";
  const rows = [
    cell("hitsHead", title, cell("count", plural(hits.length, "profile")), back),
    ...hits.map(hitRow),
  ];
  if (!hitsEnd) {
    const more = document.createElement("button");
    more.type = "button";
    more.textContent = "Show more";
    more.onclick = () => moreHits(more);
    rows.push(cell("nobody", more));
  } else if (hits.length) rows.push(cell("nobody", "That is everyone TikTok shows."));
  el("profileList").replaceChildren(...rows);
  renderBulk();
}
el("seekForm").onsubmit = (e) => {
  e.preventDefault();
  find(el("seek").value);
};

el("addForm").onsubmit = async (e) => {
  e.preventDefault();
  const text = el("paste").value;
  if (!text.trim()) {
    notice("Paste some @handles or TikTok links first.", "error");
    el("paste").focus();
    return;
  }
  leaveHits();
  const data = await add(text);
  if (!data) return;
  el("paste").value = data.unread.join("\n");
  el("addReason").value = "";
  el("addKind").value = "";
  if (data.added.length) {
    shown = "mine";
    el("filter").value = "";
    picked.clear();
    renderList();
    el("profileList").scrollTop = 0;
  }
};
el("paste").onkeydown = (e) => {
  if (e.key === "Enter" && !e.isComposing && !e.shiftKey) {
    e.preventDefault();
    el("addForm").requestSubmit();
  }
};
el("paste").onpaste = (e) => {
  const plain = e.clipboardData?.getData("text/plain") || "",
    html = e.clipboardData?.getData("text/html") || "";
  const found = new Set();
  if (html && html.length < 8_000_000) {
    const template = document.createElement("template");
    template.innerHTML = html;
    for (const link of template.content.querySelectorAll("a[href]")) {
      const match = link
        .getAttribute("href")
        .match(/^https?:\/\/(?:(?:www|m)\.)?tiktok\.com\/@([a-z0-9_.]{1,24})(?:[/?#].*)?$/i);
      if (match && !plain.toLowerCase().includes("@" + match[1].toLowerCase()))
        found.add("@" + match[1].toLowerCase());
    }
  }
  if (!found.size && plain.length < 2000) return;
  e.preventDefault();
  const lines = found.size
    ? plain.split("\n").filter((line) => line.includes("@") || line.includes("tiktok.com"))
    : [plain];
  const field = el("paste");
  field.setRangeText(
    [...found, ...lines].join("\n") + "\n",
    field.selectionStart,
    field.selectionEnd,
    "end",
  );
};
el("filter").oninput = () => {
  renderList();
  el("profileList").scrollTop = 0;
};
el("pickAll").onchange = () => {
  for (const p of visible) el("pickAll").checked ? picked.add(p.handle) : picked.delete(p.handle);
  renderList();
};
el("bulkRemove").onclick = () => {
  const all = [...picked];
  picked.clear();
  removeAll(all);
};
el("bulkKind").onchange = async () => {
  const kind = el("bulkKind").value,
    all = [...picked];
  el("bulkKind").value = "";
  if (kind && (await sendChange({ action: "change", handles: all, kind })))
    notice(plural(all.length, "account") + " moved to " + kinds[kind] + ".", "success");
};
el("bulkLevel").onchange = async () => {
  const level = el("bulkLevel").value,
    all = [...picked];
  el("bulkLevel").value = "";
  if (level && (await sendChange({ action: "change", handles: all, level })))
    notice(plural(all.length, "account") + " changed.", "success");
};
el("undoChange").onclick = async () => {
  if (await sendChange({ action: "undo" })) notice("Undone.", "success");
};

async function askPublisher(payload) {
  try {
    return await window.manageProfiles(payload);
  } catch {
    return { error: "That did not work. Try again." };
  }
}
async function openPublish() {
  el("publishText").textContent = "Reading the repo…";
  el("publishOwn").replaceChildren();
  el("publishNotice").textContent = "";
  el("publishGo").hidden = true;
  el("publish").showModal();
  const plan = await askPublisher({ action: "plan" });
  if (plan.error) {
    el("publishText").textContent = "";
    el("publishNotice").textContent = plan.error;
    return;
  }
  const say = (list, what) =>
    list.length
      ? plural(list.length, "account") + " " + what + ": " + some(list.map((h) => "@" + h)) + ". "
      : "";
  el("publishText").textContent =
    (say(plan.removed, "to take off") + say(plan.altered, "to change") ||
      "Nothing to take off or change. ") +
    (plan.own.length
      ? "Tick any of your own additions that everyone should get."
      : "You have no additions of your own to share.");
  el("publishOwn").replaceChildren(
    ...plan.own.map((p) => {
      const row = cell("publishRow"),
        line = document.createElement("label"),
        tick = document.createElement("input");
      tick.type = "checkbox";
      line.append(tick, " @" + p.handle);
      row.dataset.handle = p.handle;
      row.append(line);
      const fields = [["reason", "Reason, shown to everyone"]];
      if (p.person)
        fields.push(
          ["since", "Took BBC money on, 2027-01-01 or later"],
          ["source", "Link to the source"],
        );
      for (const [name, label] of fields) {
        const box = document.createElement("input");
        box.name = name;
        box.value = p[name];
        box.placeholder = label;
        box.setAttribute("aria-label", label + " for @" + p.handle);
        box.oninput = () => {
          tick.checked = true;
        };
        row.append(box);
      }
      return row;
    }),
  );
  el("publishGo").textContent = plan.online ? "Publish" : "Save the file";
  el("publishGo").hidden = false;
}
async function goPublish() {
  el("publishGo").disabled = true;
  el("publishNotice").textContent = "Publishing…";
  const picks = [...el("publishOwn").children]
    .filter((row) => row.querySelector("[type=checkbox]").checked)
    .map((row) => {
      const pick = { handle: row.dataset.handle };
      for (const box of row.querySelectorAll("input[name]")) pick[box.name] = box.value;
      return pick;
    });
  const answer = await askPublisher({ action: "publish", picks });
  el("publishGo").disabled = false;
  el("publishNotice").textContent = answer.error || answer.done;
  if (answer.done) el("publishGo").hidden = true;
}
el("openPublish").onclick = openPublish;
el("publishGo").onclick = goPublish;
el("publishClose").onclick = () => el("publish").close();
