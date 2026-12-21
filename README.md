# telmi-podcasts — générateur de packs Telmi

Outil personnel, sans lien avec le projet [Telmi](https://telmi.fr) lui-même : il fabrique des packs d'histoires pour une boîte Telmi à partir de podcasts.

Deux scripts pour créer des packs d'histoires pour ta boîte Telmi à partir de podcasts Radio France.

## Installation

### 1. Cloner le dépôt

```bash
git clone https://github.com/magiccyril/telmi-podcasts.git
cd telmi-podcasts
```

### 2. Dépendances système

```bash
brew install ffmpeg
pip3 install mutagen Pillow piper-tts numpy
```

### 3. Modèle de voix Piper (Béatrice)

Le modèle `.onnx` n'est pas inclus dans le dépôt (trop volumineux). Il est fourni avec **Telmi Sync** — copie-le depuis l'application :

```bash
cp "/Applications/Telmi Sync.app/Contents/Resources/extraResources/piper/voices/fr_FR-beatrice.onnx" piper_models/
```

Le fichier de configuration `fr_FR-beatrice.onnx.json` est déjà inclus dans le dépôt.

> Il existe aussi une voix masculine `fr_FR-dantsu.onnx` dans le même dossier si tu veux l'utiliser à la place.

### 4. Vérifier l'installation

```bash
python3 generate_pack.py
# doit afficher : Usage: python3 generate_pack.py <dossier_mp3>

python3 download_podcast.py
# doit afficher : Recherche :
```

---

## Utilisation

### Étape 1 — Télécharger un podcast Radio France

```bash
python3 download_podcast.py
```

Le script te pose deux questions :

1. **Un mot-clé** de recherche (ex: `zinstrus`, `classique`, `maison`)
2. **Le numéro** du podcast dans la liste de résultats

```
Recherche : zinstrus

  1. Les Zinstrus  (France Musique)
  2. Balance l'instru   (Station 2005)
  3. L'intrus de l'actu  (France Info)

Choix [1] :
```

Les épisodes sont téléchargés dans un dossier portant le nom du podcast (ex: `Les Zinstrus/`), triés du plus récent au plus ancien (`01_`, `02_`...).

Un fichier `title.png` (couverture du podcast) est aussi téléchargé dans le dossier — il sera utilisé automatiquement par `generate_pack.py`.

**Si tu relances le script**, les épisodes déjà présents sont ignorés. Seuls les nouveaux sont téléchargés et les fichiers sont renumérotés pour maintenir l'ordre.

Tu peux aussi passer l'URL directement :

```bash
python3 download_podcast.py https://www.radiofrance.fr/francemusique/podcasts/les-zinstrus
```

---

### Étape 2 — Générer le pack Telmi

```bash
python3 generate_pack.py "Les Zinstrus"
```

Le script pose deux questions :

1. **Titre du pack** (Entrée = nom du dossier)
2. **Question du menu** (Entrée = "Quelle histoire veux-tu écouter ?")

**Images générées :**
- Couverture du pack : `title.png` en 640×480, l'image affichée par la boîte, et `cover.png` en 512×512, la pochette carrée déclarée dans `metadata.json`, comme le fait Telmi Sync. Sans texte. Elle reprend le `title.png` du dossier source s'il existe, sinon la pochette du premier épisode.
- Images d'épisodes : 640×480, avec le titre en cartouche blanc en bas

Le pack est généré dans un dossier `<nom>_pack/` et zippé en `<nom>.zip` dans le même répertoire.

---

### Étape 3 — Importer dans Telmi Sync

1. Ouvre **Telmi Sync**
2. Va dans l'onglet **Bibliothèque**
3. Clique sur **Importer un pack**
4. Sélectionne le fichier `.zip` généré
5. Synchronise avec ta boîte Telmi

---

## Mettre à jour les packs (nouveaux épisodes)

Les packs suivis sont déclarés dans `podcasts.json`. Une seule commande télécharge les nouveaux épisodes et régénère uniquement les packs qui ont changé, sans poser de question :

```bash
python3 update.py                # tous les packs
python3 update.py poupouche      # seulement les packs dont le titre contient « poupouche »
python3 update.py --dry-run      # voir ce que donnent les filtres, sans rien télécharger
python3 update.py --force zinstrus  # régénérer même sans nouvel épisode
python3 update.py --install /Volumes/SD  # et copier les packs nouveaux ou modifiés sur la carte SD
```

À la fin, le script liste les ZIP à réimporter dans Telmi Sync. Chaque pack garde le même `uuid` d'une génération à l'autre, et sa `version` augmente de 1 à chaque génération.

**Où sont les fichiers :** les MP3, les packs, mais aussi `podcasts.json` et `intros/` sont sur le NAS, dans `/Volumes/Media/stories/telmi`. Monte d'abord le partage : Finder → ⌘K → `smb://192.168.81.12/Media`. Sinon le script s'arrête. Pour travailler ailleurs : `--data <dossier>`, ou la variable `TELMI_DATA`. Au premier lancement sur un dossier sans `podcasts.json`, celui du dépôt y est copié avec `intros/`. Ensuite, c'est la copie du NAS qui fait foi.

**Chaque nuit sur Harbour :** le conteneur `telmi-podcasts` (stack `host-harbour/telmi-podcasts` du dépôt homelab, voir `docker-compose.yml`) lance `update.py` à 5 h, avec un journal par nuit dans `logs/`. Pour lancer une mise à jour tout de suite, ou `--add`, `--intro`, `--cut` sans le Mac :

```bash
ssh harbour docker exec -it telmi-podcasts python3 update.py --add
```

Un verrou (`.update.lock` dans le dossier de données) empêche le Mac et Harbour de tourner en même temps. Il ne reste au Mac que la copie sur les cartes SD (`--install`).

### Ajouter un podcast

```bash
python3 update.py --add            # recherche Radio France
python3 update.py --add <URL>      # page radiofrance.fr ou flux RSS
```

Le script demande le titre du pack, l'ajoute à `podcasts.json`, puis propose de télécharger et générer tout de suite. Pour filtrer les épisodes ou regrouper des séries, modifie ensuite l'entrée à la main et vérifie avec `--dry-run`.

### Couper les pubs de début d'épisode

Certains flux (Acast…) insèrent des pubs au début, de durée variable. Écoute un épisode et note la seconde où commence le générique, puis :

```bash
python3 update.py --intro 32 nicolas                   # générique à 32 s dans le 1er MP3 du pack
python3 update.py --intro 32 nicolas --from <fichier.mp3>  # … ou dans un autre épisode
```

Les 5 secondes de générique sont enregistrées dans `intros/` et déclarées dans `podcasts.json` (`"intro"`). Dans chaque épisode, déjà téléchargé ou futur, le générique est recherché dans les 3 premières minutes et tout ce qui précède est coupé. Si le générique n'est pas trouvé, l'épisode reste intact et le script le signale (⚠). Les pubs au milieu d'un épisode ne sont pas traitées.

### Installer sur la carte SD sans Telmi Sync

`--install <racine de la carte>` copie dans `Stories/` chaque pack absent de la carte, ou dont la version locale est plus récente. Les dossiers prennent le nom que leur donnerait Telmi Sync (`<catégorie>_<âge>_<titre>_<uuid>`). L'ancienne version (même `uuid`) est supprimée, même si le titre a changé. Les histoires qui ne viennent pas de ce projet ne sont pas touchées.

Une entrée de `podcasts.json` :

```json
{
  "title": "Pierrot et Poupouche",
  "rss": "https://feeds.acast.com/public/shows/670d1795df4dd6f896655670",
  "include": ["poupouche"],
  "uuid": "…",
  "version": 0
}
```

- **Source** : `radiofrance` (id de l'émission) ou `rss` (URL du flux, pour les podcasts hors Radio France).
- **Filtre** : `include` garde les épisodes dont le titre contient au moins un des mots ; `exclude` écarte ceux qui en contiennent un. Insensible à la casse et aux accents. Plusieurs packs peuvent filtrer le même podcast.
- **Optionnel** : `question` (question du menu) et `folder` (dossier des MP3, sinon dérivé du titre).
- **Sections** : à la place de la source, `sections` regroupe plusieurs séries dans un même pack (ex. les quatre saisons de Tina). Chaque section a son `title`, sa source et, en option, `include` / `exclude` / `folder`. Sur la boîte, on choisit d'abord la section, puis l'épisode. Dans une section, le titre de la section est retiré du début des titres d'épisodes (« Tina et le serpent à plumes 3/10 : … » devient « 3/10 : … »).
- **Section « reste »** : `"others": true` sur une section lui donne tous les épisodes de sa source qu'aucune autre section du pack n'a retenus (son `exclude` s'applique toujours). Un nouvel épisode atterrit donc là tant qu'aucun thème ne le prévoit, au lieu de disparaître. Exemples : « Autres histoires » dans Les Odyssées, « Épisodes spéciaux » dans La Grimm Académie. Quand de nouveaux épisodes y arrivent, `update.py` le signale à la fin, pour qu'on les range dans un thème en ajoutant un mot-clé (ou qu'on les laisse là).
- **Nouveautés** : `"latest": 10` sur un pack à sections ajoute en tête du menu une section « Nouveautés » avec les 10 épisodes les plus récents, toutes sections confondues. Chaque épisode reste aussi dans sa section, mais ses fichiers ne sont pas dupliqués dans le pack. Utilisé pour Wild et Les Odyssées.
- **Ordre des épisodes** : par défaut, du plus récent au plus ancien. `"order": "episode"` (sur un pack, ou sur une seule section) remet chaque série dans l'ordre de ses numéros d'épisode, repérés dans les titres : « S01 - EP03 », « 3. … », « 3/5 », « Épisode 3 », « (Ep.3) », « (2e épisode) », « (Partie 2) ». Chaque série reste groupée à la place de son épisode le plus récent, et les épisodes sans numéro ne bougent pas : dans un thème des Odyssées, Versailles 1 à 5 se suivent, sans que tous les « 1/x » de séries différentes passent en tête.
- **Pubs** : `intro` (chemin d'un extrait du générique), posé par `--intro`, sur un pack ou une section.
- Pour un nouveau pack, laisse `uuid` vide : il est généré au premier lancement.

---

## Navigation sur la boîte

Une fois le pack chargé :

- **Démarrage** → la question du menu est annoncée
- **OK** → accède à la liste des épisodes
- **Naviguer** → chaque épisode est annoncé à voix haute
- **OK sur un épisode** → lance l'écoute (écran noir)
- **Fin d'un épisode** → retour à la liste positionnée sur l'épisode suivant
- **HOME pendant l'écoute** → retour à la liste positionnée sur l'épisode en cours
- **HOME depuis la liste** → menu principal
- **HOME depuis le menu** → quitte le pack

Dans un pack à sections, la liste des sections s'intercale entre le menu et les épisodes : **OK** sur une section ouvre ses épisodes, et **HOME** depuis la liste des épisodes revient à la liste des sections, positionnée sur la section en cours.
