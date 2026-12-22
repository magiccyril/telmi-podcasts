// Page d'un épisode : repérer à l'écoute le début de l'histoire.
const audio = document.querySelector("audio");
const field = document.querySelector("#start");
const show = document.querySelector("#start-text");
const submit = document.querySelector("#cut-button");

function label(s) {
  return `${Math.floor(s / 60)}:${(s % 60).toFixed(1).padStart(4, "0")}`;
}
function refresh() {
  const s = parseFloat(field.value);
  const ok = s >= 0.5;
  show.textContent = ok ? `soit ${label(s)}` : "";
  submit.disabled = !ok;
}
function set(s) {
  field.value = Math.max(0, s).toFixed(1);
  refresh();
}
function play(from) {
  audio.currentTime = Math.max(0, from);
  audio.play();
}
document.querySelectorAll("[data-jump]").forEach((b) => b.addEventListener("click", () => {
  audio.currentTime = Math.max(0, audio.currentTime + Number(b.dataset.jump));
}));
document.querySelectorAll("[data-nudge]").forEach((b) => b.addEventListener("click", () => {
  set((parseFloat(field.value) || 0) + Number(b.dataset.nudge));
  play(parseFloat(field.value) - 0.3);
}));
document.querySelector("#here").addEventListener("click", () => set(audio.currentTime));
// 0,3 s de marge, comme la coupe elle-même (MARGIN dans intro.py)
document.querySelector("#listen").addEventListener("click", () => play((parseFloat(field.value) || 0) - 0.3));
field.addEventListener("input", refresh);
document.querySelectorAll("[hidden][data-js]").forEach((x) => { x.hidden = false; });
refresh();
