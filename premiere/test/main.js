// Testextensie (Premiere stap 1b): werkt de transcript-API van Premiere in deze versie?
// "Transcript laden": zet <naam>.premiere.json naast het mediabestand op de geselecteerde clips.
// "Transcript exporteren": schrijft het transcript van Premiere naast de media als <naam>.export.premiere.json,
// zodat we het formaat zien (en de scanfilter *.premiere.json van Iconik het ook negeert).
const ppro = require("premierepro");
const fs = require("fs");

const logBox = document.getElementById("log");
function log(line) { logBox.textContent += line + "\n"; console.log(line); }

function base(mediaPath) {
  const slash = mediaPath.lastIndexOf("/");
  const dot = mediaPath.lastIndexOf(".");
  return dot > slash ? mediaPath.slice(0, dot) : mediaPath;
}

async function readText(path) {
  try { return await fs.readFile(path, { encoding: "utf-8" }); }
  catch (first) { return await fs.readFile("file:" + path, { encoding: "utf-8" }); }
}

async function writeText(path, text) {
  try { return await fs.writeFile(path, text, { encoding: "utf-8" }); }
  catch (first) { return await fs.writeFile("file:" + path, text, { encoding: "utf-8" }); }
}

async function selectedClips() {
  const project = await ppro.Project.getActiveProject();
  if (!project) throw new Error("geen project open");
  const selection = await ppro.ProjectUtils.getSelection(project);
  const items = await selection.getItems();
  const clips = [];
  for (const item of items) {
    let clip = null, path = "";
    try {
      clip = ppro.ClipProjectItem.cast(item);
      if (await clip.isSequence()) { log(`overgeslagen (sequence): ${item.name}`); continue; }
      path = await clip.getMediaFilePath();
    } catch (e) {
      log(`overgeslagen (geen clip): ${item.name}`);
      continue;
    }
    if (!path) { log(`overgeslagen (geen mediapad): ${item.name}`); continue; }
    clips.push({ project, clip, path, name: item.name });
  }
  if (!clips.length) log("Geen clips geselecteerd.");
  return clips;
}

async function hasTranscript(clip) {
  try { return ppro.Transcript.hasTranscript ? await ppro.Transcript.hasTranscript(clip) : null; }
  catch (e) { return null; }
}

async function readSegments(json, variant) {
  if (variant === "C") {
    // TextSegments.importFromJSON(json, callback): de tweede importfunctie uit de documentatie
    return await new Promise((resolve, reject) => {
      let done = false;
      const ok = ppro.TextSegments.importFromJSON(json, (segments) => { done = true; resolve(segments); });
      log(`  TextSegments.importFromJSON gaf ${ok}`);
      setTimeout(() => { if (!done) reject(new Error("callback kwam niet binnen 10 s")); }, 10000);
    });
  }
  return await ppro.Transcript.importFromJSON(json);
}

async function load(variant) {
  logBox.textContent = `Variant ${variant}\n`;
  for (const { project, clip, path, name } of await selectedClips()) {
    const jsonPath = base(path) + ".premiere.json";
    let json;
    try { json = await readText(jsonPath); }
    catch (e) { log(`${name}: geen ${jsonPath.split("/").pop()} naast de media (${e.message || e})`); continue; }
    try {
      log(`${name}: had al een transcript: ${await hasTranscript(clip)}`);
      const segments = await readSegments(json, variant);
      log(`  segmenten: ${segments ? Object.prototype.toString.call(segments) : segments}`);
      let ok = false;
      const run = () => {
        const action = ppro.Transcript.createImportTextSegmentsAction(segments, clip);
        ok = project.executeTransaction((compound) => { compound.addAction(action); }, "Transcript laden");
      };
      if (variant === "B") run(); else project.lockedAccess(run);
      await new Promise((r) => setTimeout(r, 1000));
      log(`  transactie meldt ${ok}; heeft nu transcript: ${await hasTranscript(clip)}`);
    } catch (e) {
      log(`${name}: fout ${e.message || e}`);
    }
  }
  log("Klaar. Laad de clip opnieuw in de Source Monitor en kijk in het Text-paneel.");
}

async function exportTranscript() {
  logBox.textContent = "";
  for (const { clip, path, name } of await selectedClips()) {
    try {
      const json = await ppro.Transcript.exportToJSON(clip);
      if (!json) { log(`${name}: geen transcript in Premiere`); continue; }
      const target = base(path) + ".export.premiere.json";
      await writeText(target, typeof json === "string" ? json : JSON.stringify(json, null, 2));
      log(`${name}: geschreven naar ${target}`);
    } catch (e) {
      log(`${name}: fout ${e.message || e}`);
    }
  }
}

for (const variant of ["A", "B", "C"]) {
  document.getElementById("load" + variant).addEventListener("click", () => load(variant).catch((e) => log(`fout: ${e.message || e}`)));
}
document.getElementById("export").addEventListener("click", () => exportTranscript().catch((e) => log(`fout: ${e.message || e}`)));
