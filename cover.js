// Page « Titres et pochette » : réduit l'image choisie avant de l'envoyer (le proxy refuse plus de
// 1 Mo) et en montre l'aperçu. Sans ce script, une petite image s'envoie quand même.
const input = document.querySelector("input[name=file]"), preview = document.getElementById("preview");
const note = document.getElementById("file-note"), save = document.getElementById("save"), text = note.textContent;

input.addEventListener("change", async () => {
  preview.hidden = true;
  note.textContent = text;
  const file = input.files[0];
  if (!file) return;
  if (save) save.disabled = true;
  try {
    const img = await createImageBitmap(file);
    const ratio = Math.min(1, 1200 / Math.max(img.width, img.height));
    preview.width = Math.round(img.width * ratio);
    preview.height = Math.round(img.height * ratio);
    const ctx = preview.getContext("2d");
    ctx.fillStyle = "white";
    ctx.fillRect(0, 0, preview.width, preview.height);
    ctx.drawImage(img, 0, 0, preview.width, preview.height);
    let blob;
    for (const quality of [.9, .8, .65, .5]) {
      blob = await new Promise((done) => preview.toBlob(done, "image/jpeg", quality));
      if (blob.size < 900000) break;
    }
    const files = new DataTransfer();
    files.items.add(new File([blob], "pochette.jpg", { type: "image/jpeg" }));
    input.files = files.files;
    preview.hidden = false;
    note.textContent = "C'est cette image qui sera utilisée.";
  } catch (err) {
    console.error(err);
    input.value = "";
    note.textContent = "Ce fichier n'est pas une image lisible. Essaie en JPEG ou en PNG.";
  } finally {
    if (save) save.disabled = false;
  }
});
