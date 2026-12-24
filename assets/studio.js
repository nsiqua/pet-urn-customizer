import { createViewer } from "./viewer.js";

const $ = (id) => document.getElementById(id);
const cube = "M12 2 22 7 22 17 12 22 2 17 2 7Z M2 7 12 12 22 7 M12 12V22";
const paths = {
  cube,
  front: cube + " M5 11v4l4 2v-4Z",
  side: cube + " M15 13v4l4-2v-4Z",
  top: cube + " M8 7l4-2 4 2-4 2Z",
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  expand: "M3 9V3h6 M15 3h6v6 M21 15v6h-6 M9 21H3v-6",
  shrink: "M9 3v6H3 M21 9h-6V3 M15 21v-6h6 M3 15h6v6",
  reset: "M3 4v6h6 M3 10a9 9 0 1 1 2 8",
  plus: "M4 12h16M12 4v16",
  minus: "M4 12h16",
  next: "M9 5l7 7-7 7",
  back: "M21 12H3l8-8M3 12l8 8",
  download: "M12 2v13m-6-6 6 6 6-6M3 15v6h18v-6",
  check: "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M7 12l3 3 7-7",
  pin: "M9 3h6v2l-1 1 1 5 3 2v2H6v-2l3-2 1-5-1-1Z M12 15v7",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}
document.querySelectorAll("[data-icon]").forEach((i) => i.replaceWith(icon(i.dataset.icon)));
const text = $("text"),
  weight = $("weightInput"),
  range = $("range"),
  font = $("font");
let viewer,
  config,
  model,
  meta,
  filter = "All",
  unit = "kg",
  kg = 4.5,
  printing = false;
let timer, detailTimer,
  serial = 0,
  rendering = false,
  ready = false,
  working = false;
const nameOf = (m) =>
  m.id === "base" ? "Blank Base" : m.label.replace(/ (Cat|Dog|Pet) Urn.*$| \(Complete\)$/i, "");
const thumb = (m) =>
  "/api/thumbnail?model=" + encodeURIComponent(m.id) + "&v=" + encodeURIComponent(m.revision);
const order = () => ({
  model: model.id,
  weightKg: kg,
  text: text.value.trim().replace(/\s+/g, " "),
  font: text.value.trim() ? font.value : "Arial",
  exportMode: "model_and_lid",
});
function receiptId() {
  const current = order();
  return config.activePaidOrders?.find((r) =>
    r.expiresAtMs > Date.now() && r.model === current.model &&
    r.weightKg === current.weightKg && r.text === current.text &&
    (r.font || "Arial") === current.font
  )?.sessionId || "";
}
const matches = () => Boolean(receiptId());
let pendingVerification = false;
function press(group, selected) {
  for (const b of $(group).children) b.setAttribute("aria-pressed", b === selected);
}
function message(value = "", retry = null) {
  $("message").hidden = !value;
  $("progress").textContent = value;
  $("retry").hidden = !retry;
  $("retry").onclick = retry;
}
function notice(value = "", error = false) {
  $("notice").textContent = value;
  $("notice").classList.toggle("error", error);
}
async function request(path, data) {
  const response = await fetch(
    "/api/" + path,
    data
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        }
      : { cache: "no-store" },
  );
  if (!response.ok) {
    const detail = await response.json().catch(() => null);
    throw Error(detail?.error || "Unable to complete the request.");
  }
  return response;
}
let installing = false;

function formatSize(bytes) {
  return (bytes / 1048576).toFixed(1) + " MB";
}

function showDownloadBar() {
  const summary = config.downloadSummary;
  $("downloadAllBtn").hidden = installing || !summary.availableSizeBytes;
  $("downloadAllBtn").textContent = "Download all · " + formatSize(summary.availableSizeBytes);
  $("dlProgressFill").hidden = $("cancelDownloadBtn").hidden = !installing;
}

async function installModels(id, resume = false) {
  if (installing || working) return;
  installing = true;
  updateExport();
  const info = $("downloadInfo");
  info.textContent = "Checking downloads…";
  $("dlProgressFill").removeAttribute("value");
  showDownloadBar();
  try {
    if (!resume) await request("models/download", id ? { model: id } : { all: true });
    let state;
    do {
      state = await (await request("models/download/status")).json();
      if (state.status !== "downloading") break;
      info.textContent = [state.currentLabel || state.currentModel, formatSize(state.bytesDownloaded),
        "of", formatSize(state.bytesTotal)].join(" ");
      $("dlProgressFill").max = state.bytesTotal || 1;
      $("dlProgressFill").value = state.bytesDownloaded;
      await new Promise((resolve) => setTimeout(resolve, 500));
    } while (true);
    await refresh();
    if (state.status === "error") throw Error(state.lastError || "Download failed.");
    info.textContent = state.status === "cancelled" ? "Download cancelled." : "Downloads complete.";
    const target = config.models.find((m) => m.id === id && m.installed);
    if (target && state.status !== "cancelled" && !$("library").hidden) {
      closeLibrary();
      if (target.id !== model.id) choose(target);
    }
  } catch (error) {
    info.textContent = error.message;
  } finally {
    installing = false;
    updateExport();
    showDownloadBar();
  }
}
$("downloadAllBtn").onclick = () => installModels();
$("cancelDownloadBtn").onclick = async () => {
  try {
    await request("models/download/cancel", {});
  } catch (error) {
    $("downloadInfo").textContent = error.message;
  }
};

function modelMenu(event, target) {
  if (!config.isMasterHost || config.appMode !== "master" || !target.installed ||
      target.id === "base" || installing || working) return;
  event.preventDefault();
  const menu = $("modelContextMenu");
  const confirm = $("confirmDeleteModal");
  menu.showModal();
  menu.style.left = Math.min(event.clientX, innerWidth - menu.offsetWidth) + "px";
  menu.style.top = Math.min(event.clientY, innerHeight - menu.offsetHeight) + "px";
  menu.onclick = (e) => {
    menu.close();
    if (e.target !== $("removeModel")) return;
    $("deleteInfo").textContent = "Permanently delete the local " + nameOf(target) +
      " model and its dedicated lid? Shared lids will be kept.";
    confirm.returnValue = "";
    confirm.showModal();
    confirm.onclose = async () => {
      if (confirm.returnValue !== "remove") return;
      try {
        await request("models/delete", { model: target.id });
        await refresh();
      } catch (error) {
        $("downloadInfo").textContent = error.message;
      }
    };
  };
}
$("modelDropdownBtn").oncontextmenu = (event) => modelMenu(event, model);

function showModels() {
  const list = $("results"),
    query = $("modelSearchInput").value.trim().toLowerCase();
  const models = config.models
    .filter((m) => {
      const category = { base: "Bases", dog: "Dogs", cat: "Cats" }[m.category] || "Other";
      return (filter === "All" || filter === category) && nameOf(m).toLowerCase().includes(query);
    })
    .sort(
      (a, b) => Number(b.id === "base") - Number(a.id === "base") || nameOf(a).localeCompare(nameOf(b)),
    );
  list.replaceChildren();
  for (const m of models) {
    const button = document.createElement("button");
    button.className = "result";
    const current = m.id === model.id;
    button.setAttribute("aria-pressed", current);
    const image = new Image();
    image.alt = "";
    image.loading = "lazy";
    if (m.installed) {
      image.src = thumb(m);
      image.onerror = () => image.replaceWith(icon("cube"));
      button.append(image);
    }
    button.append(document.createTextNode(nameOf(m)));
    if (!m.installed) {
      button.append(icon("download"), formatSize(m.downloadSizeBytes));
      button.title = "Download and preview " + nameOf(m);
      button.onclick = () => installModels(m.id);
    } else {
      if (current || m.id === "base") button.append(icon(current ? "check" : "pin"));
      button.onclick = () => {
        closeLibrary();
        if (!current) choose(m);
      };
      button.oncontextmenu = (event) => modelMenu(event, m);
    }
    list.append(button);
    if (m.updateAvailable) {
      const update = document.createElement("button");
      update.className = "updateModel";
      update.textContent = "Update " + nameOf(m) + " (" + formatSize(m.downloadSizeBytes) + ")";
      update.onclick = () => installModels(m.id);
      list.append(update);
    }
  }
  showDownloadBar();
  if (config.downloadState.status === "downloading" && !installing) installModels(null, true);
  if (!models.length) {
    const reset = document.createElement("button");
    reset.textContent = "Show all models";
    reset.onclick = () => {
      $("modelSearchInput").value = "";
      $("categoryTabs").firstElementChild.click();
      $("modelSearchInput").focus();
    };
    list.append("No matching models. ", reset);
  }
  list.scrollTop = 0;
}
function closeLibrary() {
  $("library").hidden = true;
  $("editor").hidden = false;
  $("modelDropdownBtn").setAttribute("aria-expanded", "false");
  $("modelDropdownBtn").focus();
}
$("modelDropdownBtn").onclick = () => {
  $("library").hidden = false;
  $("editor").hidden = true;
  $("modelDropdownBtn").setAttribute("aria-expanded", "true");
  $("modelSearchInput").value = "";
  $("categoryTabs").firstElementChild.click();
  $("modelSearchInput").focus();
  refresh();
};
$("back").onclick = closeLibrary;
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.querySelector("dialog[open]") && !$("library").hidden) closeLibrary();
});
$("modelSearchInput").oninput = showModels;
$("modelSearchInput").onkeydown = (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    $("results").querySelector(".result")?.click();
  }
  if (e.key === "ArrowDown") $("results").querySelector("button")?.focus();
};
for (const b of $("categoryTabs").children)
  b.onclick = () => {
    filter = b.textContent;
    press("categoryTabs", b);
    showModels();
  };

function commissionTier() {
  const tiers = config.commissionTiers;
  const weightKg = Math.round(kg * 100) / 100;
  const override = config.commissionOverrides?.find((rule) =>
    rule.model === model.id && weightKg >= rule.min_kg && weightKg <= rule.max_kg
  );
  return override || (
    tiers.find((tier) => tier.max_kg == null || weightKg <= Number(tier.max_kg) + 1e-9) ?? tiers.at(-1)
  );
}

function modelScale() {
  return Math.cbrt((kg * config.mlPerKg) / (meta?.sizing.origCapacityMl || model.origCapacityMl));
}

function updateExport() {
  const master = config.appMode === "master";
  const pay = !master && !matches();
  const tier = commissionTier();
  const amount =
    tier && Number.isFinite(Number(tier.amount_eur)) ? "€" + Number(tier.amount_eur).toFixed(2) : null;
  $("secondLabel").textContent = master ? "Urn & Lid Scale" : "Commission (EUR)";
  $("secondReadout").textContent = master
    ? (modelScale() * 100).toFixed(1) + "% scale"
    : amount
      ? amount + " · " + tier.label
      : "Unavailable";
  $("exportLabel").textContent = master
    ? "Download Model and Lid (.3mf)"
    : !pay
      ? "Download Paid 3MF Again"
      : amount
        ? "Pay " + amount + " & Download 3MF"
        : "Pricing unavailable";
  $("export").disabled =
    working ||
    pendingVerification ||
    !ready ||
    installing ||
    (pay && (!config.stripeConfigured || !amount));
  $("export").title = pay && !config.stripeConfigured
      ? "Stripe is not configured"
      : "";
}
function instructions() {
  if (working) return;
  if (pendingVerification) {
    notice("Payment unconfirmed. Check payment status before exporting.", true);
    return;
  }
  if (meta && !meta.hasLid && (config.stripeConfigured || config.appMode === "master" || matches()))
    notice("Matching lid missing. Export will include a placeholder.", true);
  else if (config.appMode === "licensee" && !config.stripeConfigured && !matches())
    notice("Preview available. Export requires Stripe setup.");
  else if (config.stripeTestMode && config.appMode === "licensee") notice("Stripe test mode");
  else notice();
}
function dimensions() {
  const scale = modelScale();
  const capacity = kg * config.mlPerKg;
  const ml = Math.round(capacity) + " mL";
  $("capReadout").textContent = ml + " · " + (capacity / 29.5735).toFixed(1) + " fl oz";
  const height = meta ? (meta.size[2] * scale) / meta.sizing.scale : model.origHeightMm * scale;
  $("capacity").textContent = ml;
  $("height").textContent = height.toFixed(1) + " mm";
  const diameter = (model.origDiamMm * scale).toFixed(1);
  $("diameter").textContent = diameter + " mm";
  const lidDiameter = (model.lidOrigDiamMm * scale).toFixed(1);
  const lidHeight = (model.lidOrigHeightMm * scale).toFixed(1);
  const label = model.id === "base" ? "Base" : "Urn";
  $("dimensions").textContent =
    `${label} Ø ${diameter} × ${height.toFixed(1)} mm · Lid Ø ${lidDiameter} × ${lidHeight} mm`;
  $("scale").textContent = (scale * 100).toFixed(1) + "%";
  return scale;
}
function layout() {
  $("layout").hidden = !printing;
  $("plates").textContent = meta
    ? (meta.layout.plate_count === 1 ? "1 plate" : "2 plates") + "   ·   2 parts"
    : "Calculating…";
  $("plateSize").textContent = meta ? meta.plate + " × " + meta.plate + " mm" : "";
  const warnings = [];
  if (meta && !meta.hasLid) warnings.push("Placeholder lid. Matching STL missing.");
  if (meta && Math.max(...meta.size.slice(0, 2)) > meta.plate - 20)
    warnings.push("Check fit. Model exceeds the plate margin.");
  $("warning").textContent = warnings.join(" ");
}
function choose(m, initialWeight = m.typicalWeightKg) {
  model = m;
  meta = null;
  viewer.clear();
  $("modelName").textContent = nameOf(m);
  $("currentThumb").hidden = false;
  $("currentThumb").src = thumb(m);
  $("currentThumb").onerror = () => {
    $("currentThumb").hidden = true;
  };
  kg = Math.min(
    config.maxWeightKg,
    Math.max(config.minWeightKg, initialWeight ?? config.defaultWeightKg),
  );
  syncWeight();
  layout();
  queue(0);
}
function queue(delay = 420) {
  ready = false;
  serial++;
  clearTimeout(timer);
  clearTimeout(detailTimer);
  $("count").textContent = text.value.length + " / " + config.maxChars;
  $("fontChoice").hidden = !text.value.trim() || font.options.length < 2;
  dimensions();
  updateExport();
  instructions();
  if (meta) message("Updating preview…");
  else message("Loading " + nameOf(model) + "…");
  timer = setTimeout(renderPreview, delay);
}
async function checkDetail(ticket) {
  if (ticket !== serial) return;
  try {
    const status = await (await request("status")).json();
    if (ticket !== serial) return;
    if (status.baseDetail === "failed") throw Error("Detail unavailable");
    if (status.baseDetail === "ready" && !working) {
      const current = status.models.find((m) => m.id === model.id);
      if (current?.revision !== model.revision) return refresh();
      return renderPreview(true);
    }
    detailTimer = setTimeout(checkDetail, 1500, ticket);
  } catch {
    if (ticket === serial) $("baseDetail").textContent = "Simplified preview";
  }
}
async function renderPreview(refining = false) {
  if (rendering) return;
  rendering = true;
  const ticket = serial;
  try {
    const response = await request("studio", { ...order(), includeBody: !meta });
    const info = JSON.parse(response.headers.get("X-Studio"));
    const buffer = await response.arrayBuffer();
    if (ticket !== serial) return;
    viewer.update(info, buffer);
    meta = info;
    $("baseDetail").textContent = info.detailed ? "Bambu Studio" : "Preparing base detail…";
    if (!info.detailed) detailTimer = setTimeout(checkDetail, 1500, ticket);
    ready = true;
    layout();
    dimensions();
    message();
    if (!info.hasLid && !$("notice").textContent) instructions();
  } catch (error) {
    if (ticket === serial) {
      if (refining) $("baseDetail").textContent = "Simplified preview";
      else message(error.message, () => queue(0));
    }
  } finally {
    rendering = false;
    updateExport();
    if (ticket !== serial) {
      clearTimeout(timer);
      timer = setTimeout(renderPreview, 50);
    }
  }
}
const LB_PER_KG = 2.20462262;
const factor = () => (unit === "kg" ? 1 : LB_PER_KG);
const displayKg = () => kg.toFixed(kg === Number(kg.toFixed(1)) ? 1 : 2);
function syncWeight(editing = false) {
  if (!editing) weight.value = unit === "kg" ? displayKg() : (kg * LB_PER_KG).toFixed(1);
  $("convertedWeight").textContent =
    unit === "kg" ? "/ " + (kg * LB_PER_KG).toFixed(1) + " lbs" : "/ " + displayKg() + " kg";
  weight.style.width = editing ? "5ch" : weight.value.length - 0.25 + "ch";
  weight.min = (config.minWeightKg * factor()).toFixed(1);
  weight.max = (config.maxWeightKg * factor()).toFixed(1);
  $("unit").textContent = unit;
  range.value = kg;
  range.setAttribute("aria-valuetext", weight.value + " " + unit);
  range.style.setProperty("--pct", (100 * (kg - range.min)) / (range.max - range.min) + "%");
  $("minus").disabled = kg <= config.minWeightKg;
  $("plus").disabled = kg >= config.maxWeightKg;
}
function changeWeight(value, delay, editing = false) {
  const previous = kg;
  kg = Math.min(config.maxWeightKg, Math.max(config.minWeightKg, Number(value.toFixed(2))));
  syncWeight(editing);
  if (kg !== previous) {
    if (!printing) viewer.resizeModel(dimensions());
    queue(delay);
  }
}
for (const b of $("units").children)
  b.onclick = () => {
    unit = b.textContent;
    press("units", b);
    syncWeight();
  };
$("minus").onclick = () => changeWeight(kg - 0.1 / factor());
$("plus").onclick = () => changeWeight(kg + 0.1 / factor());
function typedWeight() {
  if (!weight.value) return model.typicalWeightKg ?? config.defaultWeightKg;
  const value = weight.valueAsNumber;
  return unit === "kg" ? Number(value.toFixed(1)) : value / LB_PER_KG;
}
weight.oninput = () => {
  if (weight.value && !weight.validity.rangeUnderflow && !weight.validity.rangeOverflow) {
    changeWeight(typedWeight(), 420, true);
  } else {
    $("export").disabled = true;
  }
};
weight.onchange = () => changeWeight(typedWeight(), 0);
weight.onblur = () => {
  syncWeight();
  updateExport();
};
weight.onkeydown = (e) => {
  if (e.key === "Enter") weight.blur();
};
range.oninput = () => changeWeight(Math.round(Number(range.value) * 10) / 10);
range.onkeydown = (e) => {
  if (["ArrowLeft", "ArrowRight", "ArrowDown", "ArrowUp"].includes(e.key)) {
    e.preventDefault();
    changeWeight(kg + ((["ArrowUp", "ArrowRight"].includes(e.key) ? 1 : -1) * 0.1) / factor());
  }
};
text.oninput = () => queue();
text.onkeydown = (e) => {
  if (e.key === "Enter") queue(0);
};
font.onchange = () => queue(0);
for (const b of $("tabs").children)
  b.onclick = () => {
    printing = b === $("tabs").lastElementChild;
    press("tabs", b);
    $("scene").classList.toggle("print", printing);
    layout();
    viewer.setPrint(printing);
  };
for (const b of $("tools").children) b.onclick = () => viewer.focus(b.dataset.view);
$("fullscreen").onclick = async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await $("stage").requestFullscreen();
  } catch {
    message("Fullscreen is unavailable in this window.", () => message());
  }
};
document.onfullscreenchange = () => {
  $("fullscreen").replaceChildren(icon(document.fullscreenElement ? "shrink" : "expand"));
  $("fullscreen").title = document.fullscreenElement ? "Exit fullscreen" : "Fullscreen";
  $("fullscreen").setAttribute("aria-label", $("fullscreen").title);
};

function lock(value) {
  working = value;
  $("editor").disabled = value;
  updateExport();
}
async function download() {
  lock(true);
  const started = performance.now();
  try {
    const current = order();
    let checkoutSessionId = receiptId();
    if (config.appMode === "licensee" && !matches()) {
      notice("Opening Stripe Checkout (€" + Number(commissionTier().amount_eur).toFixed(2) + ")…");
      const session = await (await request("checkout/create", current)).json();
      if (session.alreadyPaid && session.sessionId) {
        checkoutSessionId = session.sessionId;
        config.activePaidOrders.unshift(session);
      } else {
        const url = new URL(session.checkoutUrl);
        if (url.origin !== "https://checkout.stripe.com") throw Error("Invalid checkout address.");
        sessionStorage.setItem("pendingUrnOrder", JSON.stringify(current));
        location.assign(url.href);
        return;
      }
    }
    notice(`Building Bambu Studio 3MF (${displayKg()} kg · ${$("capacity").textContent})…`);
    const res = await request("engrave", {
      ...current,
      exportFormat: "3mf",
      checkoutSessionId,
    });
    const file = await res.blob();
    const url = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = url;
    link.download = decodeURIComponent(res.headers.get("X-Filename") || "Urn.3mf");
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    const elapsed = ((performance.now() - started) / 1000).toFixed(1);
    notice(`Downloading ${link.download} (${(file.size / 1e6).toFixed(1)} MB, ${elapsed} s).`);
  } catch (error) {
    notice(error.message, true);
  } finally {
    lock(false);
  }
}
$("export").onclick = download;
function modes() {
  $("modeBar").hidden = !config.isMasterHost;
  $("stripeBadge").textContent = !config.stripeConfigured
    ? "No Stripe Key"
    : config.stripeTestMode
      ? "Stripe Test"
      : "Stripe Live";
  press("mode", config.appMode === "master" ? $("mode").firstElementChild : $("mode").lastElementChild);
}
for (const b of $("mode").children)
  b.onclick = async () => {
    lock(true);
    try {
      Object.assign(config, await (await request("mode", { mode: b.textContent.toLowerCase() })).json());
      modes();
    } catch (error) {
      notice(error.message, true);
      return;
    } finally {
      lock(false);
    }
    instructions();
    await refresh();
  };
let refreshing = false;
async function refresh() {
  if (!model || working || refreshing || pendingVerification) return;
  refreshing = true;
  try {
    const next = await (await request("status")).json();
    if (!next.ready || working || !next.models.length) return;
    const catalogChanged = JSON.stringify(config.models) !== JSON.stringify(next.models);
    const changed = next.appMode !== config.appMode || next.stripeConfigured !== config.stripeConfigured;
    config = next;
    modes();
    range.min = config.minWeightKg;
    range.max = config.maxWeightKg;
    text.maxLength = config.maxChars;
    const current = config.models.find((m) => m.id === model.id);
    if (!current?.installed) choose(config.models.find((m) => m.installed));
    else if (current.revision !== model.revision) choose(current, kg);
    else {
      model = current;
      dimensions();
    }
    if ((catalogChanged || changed) && !$("library").hidden) showModels();
    if (changed) instructions();
    updateExport();
  } catch {
    notice("Studio disconnected. Reopen the model list to reconnect.", true);
  } finally {
    refreshing = false;
  }
}
window.addEventListener("focus", refresh);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") refresh();
});
async function start() {
  try {
    viewer ??= createViewer($("view"));
    message("Loading local models…");
    config = await (await request("status")).json();
    if (config.error) throw Error(config.error);
    if (!config.ready) {
      setTimeout(start, 1000);
      return;
    }
    const params = new URLSearchParams(location.search);
    const sid = params.get("stripe_session_id"),
      cancel = params.has("stripe_cancelled");
    let saved = null;
    try {
      if (sid || cancel) saved = JSON.parse(sessionStorage.getItem("pendingUrnOrder"));
    } catch {
      saved = null;
    }
    if (sid && !cancel) {
      message("Verifying payment…");
      pendingVerification = true;
      try {
        const receipt = await (
          await request("checkout/session?session_id=" + encodeURIComponent(sid))
        ).json();
        saved = { ...saved, ...receipt };
        pendingVerification = !receipt.paid && !receipt.expired;
      } catch (error) {
        if (!saved) throw error;
      }
      $("verify").hidden = !pendingVerification;
    }
    font.replaceChildren(...config.fonts.map((f) => new Option(f, f)));
    range.min = config.minWeightKg;
    range.max = config.maxWeightKg;
    text.maxLength = config.maxChars;
    if (saved) {
      if (
        !config.models.some((m) => m.installed && m.id === saved.model) ||
        !config.fonts.includes(saved.font || "Arial")
      )
        throw Error("Restore the original model and font before resuming this order.");
      font.value = saved.font || "Arial";
      text.value = saved.text;
    }
    modes();
    const selected =
      config.models.find((m) => m.installed && m.id === (saved?.model || params.get("model"))) ||
      config.models.find((m) => m.installed);
    choose(selected, saved?.weightKg);
    lock(false);
    if (pendingVerification) return;
    if (sid || cancel) {
      history.replaceState(null, "", location.pathname);
      try {
        sessionStorage.removeItem("pendingUrnOrder");
      } catch {}
      if (saved?.expired) {
        notice("The 24-hour receipt has expired. A new checkout is required.", true);
      } else if (sid && !cancel) {
        config.activePaidOrders.unshift(saved);
        await download();
      } else notice("Checkout cancelled. Your design is still here.");
    } else if (matchMedia("(pointer: fine)").matches) text.focus({ preventScroll: true });
  } catch (error) {
    message(error.message, start);
  }
}
$("verify").onclick = () => {
  $("verify").hidden = true;
  lock(true);
  start();
};
start();
