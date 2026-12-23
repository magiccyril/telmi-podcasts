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
- Couverture du pack : `title.png` en 640×480, l'image affichée par la boîte, et `cover.png` en 512×512, la pochette carrée déclarée dans `metadata.json`, comme le fait Telmi Sync. Sans texte. Pour un podcast découpé en sections, c'est l'image officielle du flux (gardée dans `.couvertures/`, à supprimer pour la rafraîchir). Sinon, elle reprend le `title.png` du dossier source s'il existe, ou la pochette du premier épisode. Les images carrées ne sont pas étirées : elles sont centrées, et les côtés remplis par leurs bords floutés.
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

Un verrou (`.update.lock` dans le dossier de données) empêche le Mac et Harbour de tourner en même temps. Si une mise à jour est tuée, il est ignoré au bout de 10 minutes : rien à supprimer à la main, il suffit de relancer. Il ne reste au Mac que la copie sur les cartes SD (`--install`).

### Backoffice

`web.py` sert une page web sur Harbour (`https://telmi.18ruedivona.fr`, derrière Authelia) : packs et épisodes, résultat des mises à jour, coupe des pubs non reconnues (à l'écoute, annulable), génériques, rangement et exclusion d'un épisode, gestion des sections d'un pack, copie sur les cartes SD, ajout ou retrait d'un podcast, titres raccourcis et choix de la pochette, mise à jour à la demande. Retirer un podcast arrête son suivi sans effacer ses fichiers, et on peut le remettre. Pour l'essayer sur le Mac : `python3 web.py --data <dossier>`, puis <http://127.0.0.1:8080>.

### Ajouter un podcast

Le plus simple est la page « Ajouter » du backoffice. Elle accepte un nom de podcast Radio France, un lien Apple Podcasts ou l'adresse d'un flux RSS.

1. Vérifier la liste des épisodes, écarter les titres inutiles (bande-annonce, extraits pour abonnés…), choisir la pochette. Si tous les titres finissent par le même texte, il est proposé dans « Texte à retirer des titres ».
2. « Ajouter et télécharger », ou « Ajouter et découper en sections » pour préparer le menu avant de télécharger quoi que ce soit.
3. Écouter le début d'un ou deux épisodes. S'il y a une pub, enregistrer le générique depuis la page d'un épisode : la section « Pub du début » de la page du pack le montre ensuite.

« Titres et pochette », sur la page d'un pack, change ces réglages plus tard.

En ligne de commande :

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

Les 5 secondes de générique sont enregistrées dans `intros/` et déclarées dans `podcasts.json` (`"intro"`). Dans chaque épisode, déjà téléchargé ou futur, le générique est recherché dans les 3 premières minutes et tout ce qui précède est coupé. Si le générique n'est pas trouvé, l'épisode reste intact et le script le signale (⚠). Un podcast peut avoir plusieurs génériques : relancer `--intro`, ou passer par le backoffice, en ajoute un. Un épisode qui commence en plein générique est reconnu comme sans pub. 

#### Annonces à la fin ou au milieu

Pour un flux RSS, chaque mise à jour compare la durée des MP3 à celle qu'annonce le flux (`lengths.py`). Un épisode qui la dépasse de plus de 3 s contient sans doute une annonce : il est retéléchargé, sa pub du début est coupée, et il ne remplace l'ancien que si sa durée est la bonne. Les annonces changent d'un téléchargement à l'autre, donc deux essais sont faits par mise à jour. Au bout de dix, l'épisode est signalé « Annonce possible » au backoffice : à écouter, puis couper, ou « Il n'y a pas de pub » si c'est la durée du flux qui est fausse.

Les retéléchargements s'arrêtent après 60 minutes et reprennent à la mise à jour suivante (`TELMI_REPAIR_MINUTES` pour changer).

### Synchroniser une Miyoo (carte SD)

Harbour prépare les packs chaque nuit ; il ne reste que la copie, une carte à la fois.

**Avec le backoffice** (Chrome ou Edge, sur un ordinateur) :

1. Éteindre la console, mettre sa carte SD dans l'ordinateur. Avant la toute première copie, sauvegarder la carte (étape 2 ci-dessous).
2. Page « Cartes » → « Choisir la carte », désigner la carte elle-même (pas un dossier dedans) et accepter la modification.
3. Donner un nom à la carte la première fois, décocher les packs dont on ne veut pas dessus (la carte s'en souvient), puis « Copier ».
4. Garder l'onglet ouvert jusqu'à « C'est fait », puis éjecter la carte depuis le Finder.

Seuls les fichiers nouveaux sont copiés. Une copie interrompue reprend où elle en était : choisir la carte à nouveau et relancer. Les histoires qui ne viennent pas de ce projet ne sont pas touchées, et un pack retiré du backoffice reste sur la carte.

**Avec le Terminal**, depuis le Mac :

1. **Préparer** : éteindre la console, mettre sa carte SD dans le Mac, et vérifier que le partage du NAS est monté (Finder → ⌘K → `smb://192.168.81.12/Media`).
2. **Sauvegarder la carte** avant la première synchronisation, puis après chaque ajout de packs par Telmi Sync, et avant de toucher à Telmi OS. Les packs Lunii convertis n'existent que sur les cartes et dans ces copies. Un dossier par carte, sur le NAS :

   ```bash
   rsync -rlt --exclude='.DS_Store' --exclude='._*' /Volumes/NOM_DE_LA_CARTE/ "/Volumes/Media/stories/sauvegarde-sd/PRENOM/"
   ```
3. **Vérifier la place libre** : les 17 packs font environ 14 Go (décembre 2026). Une nouvelle version est copiée en entier avant que l'ancienne soit effacée : garder au moins 4 Go libres, en plus de la taille des packs pas encore présents sur la carte.
4. **Copier**, avec le nom de la carte affiché dans le Finder (`BOOTFS` en octobre 2026) :

   ```bash
   python3 ~/Code/telmi-podcasts/update.py --install /Volumes/NOM_DE_LA_CARTE
   ```

   Le script cherche d'abord les nouveaux épisodes (moins d'une minute s'il n'y en a pas), puis copie les packs absents ou plus récents. Pour n'en copier que certains, ajouter des mots de leur titre : `… --install /Volumes/NOM_DE_LA_CARTE bestioles odyssees`.
5. **Éjecter** la carte depuis le Finder, puis la remettre dans la console.
6. **Vérifier** : ouvrir un pack mis à jour, lancer un épisode, et regarder qu'aucun pack n'apparaît en double.

En cas de problème :

- « Une mise à jour tourne déjà » : Harbour ou le backoffice est en train de travailler. Attendre la fin et relancer.
- Copie interrompue (carte retirée, plus de place) : relancer la même commande, elle reprend proprement.
- Pack en double : l'un des deux a un autre `uuid` (ancien pack de Telmi Sync). Le supprimer à la main dans `Stories/`.

### Ce que fait `--install`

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
- **Section « reste »** : `"others": true` sur une section lui donne tous les épisodes de sa source qu'aucune autre section du pack n'a retenus (son `exclude` s'applique toujours). Un nouvel épisode atterrit donc là tant qu'aucun thème ne le prévoit, au lieu de disparaître. Exemples : « Autres histoires » dans Les Odyssées, « Épisodes spéciaux » dans La Grimm Académie. Le backoffice les signale « À ranger » tant qu'on ne les a pas rangés dans un thème, laissés là ou exclus.
- **Sections au backoffice** (page « Sections » d'un pack) : ajouter, modifier, déplacer ou supprimer une section, ou découper un pack simple. On voit les épisodes avant d'enregistrer, et on peut en cocher ou décocher à la main. Les fichiers déjà téléchargés sont déplacés, jamais retéléchargés ; ceux qui n'ont plus de section vont dans `.exclus/` et en reviennent si une section les reprend. La page montre aussi les épisodes du flux qu'aucune section ne prend.
- **Choix par épisode**, faits depuis la page d'un épisode au backoffice : le ranger dans une autre section du même podcast, le laisser dans la section « reste », ou l'exclure du pack. Ils passent avant les mots-clés et restent valables aux mises à jour suivantes. Un épisode exclu est gardé dans `.exclus/` et peut être remis depuis la page du pack.
- **Titres** : `"title_cut": ["texte"]` sur un pack retire ce texte des titres affichés et lus par la boîte. Les émojis sont toujours retirés.
- **Pochette** : `"cover": "podcast"` sur un pack simple garde l'image officielle du podcast même si des épisodes sont écartés. Sans ça, un pack filtré prend l'image de son épisode le plus récent. Au backoffice, la page « Titres et pochette » permet de choisir, pour n'importe quel pack, l'image du podcast, celle d'un épisode ou une image importée : elle est gardée dans `.couvertures/` et `"cover"` contient alors son nom de fichier.
- **Nouveautés** : `"latest": 10` sur un pack à sections ajoute en tête du menu une section « Nouveautés » avec les 10 épisodes les plus récents, toutes sections confondues. Chaque épisode reste aussi dans sa section, mais ses fichiers ne sont pas dupliqués dans le pack. Utilisé pour Wild et Les Odyssées.
- **Ordre des épisodes** : par défaut, du plus récent au plus ancien. `"order": "episode"` (sur un pack, ou sur une seule section) remet chaque série dans l'ordre de ses numéros d'épisode, repérés dans les titres : « S01 - EP03 », « 3. … », « 3/5 », « Épisode 3 », « (Ep.3) », « (2e épisode) », « (Partie 2) », « Chap. 12 - … », « Chapitre 7 et 8 - … ». Chaque série reste groupée à la place de son épisode le plus récent, et les épisodes sans numéro ne bougent pas : dans un thème des Odyssées, Versailles 1 à 5 se suivent, sans que tous les « 1/x » de séries différentes passent en tête.
- **Pubs** : `intro` (chemin d'un extrait du générique), posé par `--intro`, sur un pack ou une section. Sans générique stable, `"ads": "witness"` mesure la pub en comparant l'épisode à deux autres du même flux, que le pack ne retient pas ; `"witness_rss": "<flux>"` sur le pack les prend dans un autre podcast de la même plateforme (Pierrot et Poupouche et Le Petit Nicolas : ceux d'« Encore une histoire »).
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
