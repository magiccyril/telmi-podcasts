// Page « Cartes » : copie les packs sur la carte SD branchée à l'ordinateur (Chrome ou Edge).
// Sur la carte, les sons et images portent un nom tiré de leur contenu : ceux qui y sont déjà ne
// sont jamais recopiés. nodes.json (le menu) est écrit après eux, metadata.json (la version) tout
// à la fin : une copie interrompue reprend où elle en était, sans abîmer l'ancienne version.
const $ = (id) => document.getElementById(id);
const CARD_FILE = ".telmi-podcasts.json";
let card = null, busy = false, stopped = false;

function size(n) {
  return n >= 1e9 ? `${(n / 1e9).toFixed(1).replace(".", ",")} Go` : `${Math.max(1, Math.round(n / 1e6))} Mo`;
}
function count(n, word) { return `${n} ${word}${n > 1 ? "s" : ""}`; }
function say(text, warn = false) {
  $("say").textContent = text;
  $("say").className = warn ? "notice" : "";
}

async function ask(url, options = {}) {
  let r;
  try {
    r = await fetch(url, { cache: "no-store", redirect: "manual", ...options });
  } catch {
    throw new Error("Harbour ne répond plus. Vérifie le réseau, puis recommence : la copie reprendra où elle en est.");
  }
  if (r.type === "opaqueredirect" || r.status === 401)
    throw new Error("Ta session a expiré. Recharge la page pour te reconnecter : la copie reprendra où elle en est.");
  if (!r.ok) throw new Error((r.status === 409 && await r.text()) || `Harbour a répondu une erreur (${r.status}).`);
  return r;
}

async function readJson(dir, name) {
  try {
    return JSON.parse(await (await (await dir.getFileHandle(name)).getFile()).text());
  } catch (err) {
    if (err.name === "NotFoundError" || err instanceof SyntaxError) return null;
    throw err;
  }
}
async function write(dir, name, content) {
  const out = await (await dir.getFileHandle(name, { create: true })).createWritable();
  try {
    await out.write(content);
    await out.close();
  } catch (err) {
    await out.abort().catch(() => {});
    throw err;
  }
}
async function sizes(dir) {   // nom → taille des fichiers d'un dossier
  const found = new Map();
  for await (const [name, handle] of dir.entries())
    if (handle.kind === "file" && !name.startsWith(".")) found.set(name, (await handle.getFile()).size);
  return found;
}

async function readCard(root) {
  let stories;
  try {
    stories = await root.getDirectoryHandle("Stories");
  } catch (err) {
    if (err.name !== "NotFoundError") throw err;
    throw new Error("Ce dossier n'est pas une carte Telmi : il n'a pas de dossier « Stories ». Choisis la carte elle-même.");
  }
  const packs = new Map();   // uuid → [{folder, version}]
  let others = 0;
  const { packs: ours } = await (await ask("/cartes.json")).json();
  const known = new Set(ours.map((p) => p.uuid));
  for await (const [folder, dir] of stories.entries()) {
    if (dir.kind !== "directory" || folder.startsWith(".")) continue;
    const md = await readJson(dir, "metadata.json");
    // Copie interrompue : pas encore de metadata.json, mais le dossier porte l'uuid
    const uuid = md?.uuid ?? ours.find((p) => p.folder === folder)?.uuid;
    if (!known.has(uuid)) { others++; continue; }
    packs.set(uuid, [...(packs.get(uuid) ?? []), { folder, version: parseInt(md?.version ?? "0", 10) || 0 }]);
  }
  const me = (await readJson(root, CARD_FILE)) ?? { id: crypto.randomUUID(), name: "", skip: [] };
  return { root, stories, packs, others, ours, me };
}

// Fichiers du pack absents de la carte, et place qu'ils prennent
async function missing(pack, plan) {
  const absent = [];
  let dir = null;
  try { dir = await card.stories.getDirectoryHandle(pack.folder); } catch (err) { if (err.name !== "NotFoundError") throw err; }
  for (const sub of ["audios", "images"]) {
    let there = new Map();
    if (dir) try { there = await sizes(await dir.getDirectoryHandle(sub)); } catch (err) { if (err.name !== "NotFoundError") throw err; }
    absent.push(...plan.files.filter((f) => f.dir === sub && there.get(f.name) !== f.size));
  }
  return absent;
}

function state(pack) {
  const here = card.packs.get(pack.uuid) ?? [];
  if (!here.length) return "absent";
  return here.length === 1 && here[0].folder === pack.folder && here[0].version >= pack.version ? "ok" : "old";
}

function show() {
  const list = $("packs");
  list.replaceChildren();
  for (const pack of card.ours) {
    const li = document.createElement("li"), label = document.createElement("label"), box = document.createElement("input");
    const title = document.createElement("span"), note = document.createElement("span");
    const what = state(pack);
    label.className = "check";
    box.type = "checkbox";
    box.value = pack.uuid;
    box.checked = !card.me.skip.includes(pack.uuid);
    box.addEventListener("change", refresh);
    title.textContent = pack.title;
    note.textContent = { absent: "pas sur la carte", old: "à mettre à jour", ok: "à jour" }[what];
    note.id = `note-${pack.uuid}`;
    label.append(box, title);
    li.append(label, note);
    list.append(li);
  }
  $("name").value = card.me.name;
  $("others").textContent = card.others ? `${count(card.others, "autre")} histoire${card.others > 1 ? "s" : ""} sur la carte : on n'y touche pas.` : "";
  $("card").hidden = false;
  $("copy").hidden = false;
  refresh();
}

function wanted() {
  const on = new Set([...document.querySelectorAll("#packs input:checked")].map((b) => b.value));
  return card.ours.filter((p) => on.has(p.uuid) && state(p) !== "ok");
}
function refresh() {
  const n = wanted().length;
  $("copy").disabled = busy || !n;
  $("copy").textContent = n ? `Copier ${count(n, "pack")}` : "Rien à copier";
}

async function copyPack(pack, plan, absent, step) {
  const dir = await card.stories.getDirectoryHandle(pack.folder, { create: true });
  const subs = { "": dir };
  for (const sub of ["audios", "images"]) subs[sub] = await dir.getDirectoryHandle(sub, { create: true });
  const base = `/carte-fichier/${pack.uuid}/${plan.version}/`;
  const queue = [...plan.files.filter((f) => !f.dir), ...absent];
  let failed = null;
  const worker = async () => {
    for (let f; !failed && !stopped && (f = queue.shift());) {
      try {
        const data = await (await ask(base + (f.dir || "racine") + "/" + f.name)).blob();
        if (data.size !== f.size) throw new Error("Un fichier est arrivé incomplet. Recommence : la copie reprendra où elle en est.");
        await write(subs[f.dir], f.name, data);
        step(f.size);
      } catch (err) { failed ??= err; }
    }
  };
  await Promise.all([worker(), worker(), worker()]);
  if (failed) throw failed;
  if (stopped) return false;
  await write(dir, "nodes.json", plan.nodes);
  // Le menu ne cite plus les anciens fichiers : on peut les enlever
  for (const sub of ["audios", "images"]) {
    const keep = new Set(plan.files.filter((f) => f.dir === sub).map((f) => f.name));
    for (const name of (await sizes(subs[sub])).keys())
      if (!keep.has(name)) await subs[sub].removeEntry(name);
  }
  for (const old of card.packs.get(pack.uuid) ?? [])   // ancien titre du même pack
    if (old.folder !== pack.folder) await card.stories.removeEntry(old.folder, { recursive: true });
  await write(dir, "metadata.json", plan.metadata);
  card.packs.set(pack.uuid, [{ folder: pack.folder, version: plan.version }]);
  return true;
}

async function report() {
  const body = new URLSearchParams({ id: card.me.id, name: card.me.name });
  for (const { uuid } of card.ours) {   // les packs décochés ne sont pas attendus sur cette carte
    const here = card.packs.get(uuid) ?? [{ version: 0 }];
    if (!card.me.skip.includes(uuid)) body.append("pack", `${uuid}:${Math.min(...here.map((h) => h.version))}`);
  }
  await ask("/carte-faite", { method: "POST", body });
}

async function copy() {
  const name = $("name").value.trim();
  if (!name) { say("Donne d'abord un nom à cette carte.", true); $("name").focus(); return; }
  let lock = null;
  try {
    stopped = false;
    setBusy(true);
    lock = await navigator.wakeLock?.request("screen").catch(() => null);   // le Mac ne s'endort pas
    card.me = { ...card.me, name, skip: [...document.querySelectorAll("#packs input:not(:checked)")].map((b) => b.value) };
    await write(card.root, CARD_FILE, JSON.stringify(card.me, null, 2));
    const jobs = [];
    let total = 0, done = 0;
    for (const pack of wanted()) {
      say(`Comparaison de ${pack.title}…`);
      const plan = await (await ask(`/carte-pack/${pack.uuid}`)).json();
      const absent = await missing(pack, plan);
      total += [...plan.files.filter((f) => !f.dir), ...absent].reduce((n, f) => n + f.size, 0);
      jobs.push({ pack: { ...pack, folder: plan.folder }, plan, absent });
      if (stopped) break;
    }
    const start = Date.now();
    $("bar").hidden = false;
    $("bar").max = total;
    let copied = 0;
    for (const { pack, plan, absent } of jobs) {
      if (stopped) break;
      const step = (n) => {
        done += n;
        $("bar").value = done;
        const left = (Date.now() - start) / done * (total - done) / 60000;
        say(`${pack.title} : ${size(done)} sur ${size(total)}` + (Date.now() - start > 8000 ? `, encore ${left < 1 ? "moins d'une minute" : `${Math.round(left)} min environ`}` : ""));
      };
      say(`${pack.title}…`);
      if (await copyPack(pack, plan, absent, step)) {
        copied++;
        $(`note-${pack.uuid}`).textContent = "à jour";
      }
    }
    await report();
    if (stopped) say("Copie arrêtée. Elle reprendra où elle en est. D'ici là, un nouveau pack à moitié copié ne marchera pas sur la boîte.", true);
    else say(`C'est fait : ${count(copied, "pack")} copié${copied > 1 ? "s" : ""}. Éjecte la carte depuis le Finder avant de la retirer.`);
  } catch (err) {
    console.error(err);
    say(err.name === "QuotaExceededError" ? "Il n'y a plus assez de place sur la carte."
      : ["NotFoundError", "NotReadableError", "InvalidStateError"].includes(err.name) ? "La carte ne répond plus. Rebranche-la, puis choisis-la à nouveau : la copie reprendra où elle en est."
      : err.name === "NotAllowedError" ? "Chrome n'a pas le droit d'écrire sur la carte. Choisis-la à nouveau et accepte la modification."
      : err.message, true);
  } finally {
    lock?.release().catch(() => {});
    setBusy(false);
  }
}

function setBusy(on) {
  busy = on;
  $("pick").disabled = on;
  $("stop").hidden = !on;
  $("copy").hidden = on;
  if (!on) $("bar").hidden = true;
  for (const box of document.querySelectorAll("#packs input, #name")) box.disabled = on;
  if (card) refresh();
}

async function open(root) {
  try {
    say("Lecture de la carte…");
    $("card").hidden = true;
    card = await readCard(root);
    show();
    say("");
  } catch (err) {
    console.error(err);
    say(err.message, true);
  }
}

if (!window.showDirectoryPicker) {
  $("pick").disabled = true;
  say("Ce navigateur ne sait pas écrire sur une carte. Ouvre cette page dans Chrome ou Edge, sur un ordinateur.", true);
}
$("pick").addEventListener("click", async () => {
  let root;
  try {
    root = await window.showDirectoryPicker({ id: "carte", mode: "readwrite" });
  } catch (err) {
    if (err.name !== "AbortError") say(`Chrome refuse ce dossier : ${err.message}`, true);
    return;
  }
  await open(root);
});
$("copy").addEventListener("click", copy);
$("stop").addEventListener("click", () => { stopped = true; say("Arrêt après le fichier en cours…"); });
window.addEventListener("beforeunload", (ev) => { if (busy) ev.preventDefault(); });
