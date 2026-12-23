# telmi-podcasts — générateur de packs Telmi

Outil personnel, distinct du projet Telmi (telmi.fr, Telmi OS, Telmi Sync), dont il produit le format de packs. Renommé `telmi` → `telmi-podcasts` le 2026-12-21 pour éviter la confusion.

## Contexte projet

Cyril a une boîte à histoire **Telmi** (conteuse open source pour enfants, telmi.fr). Ce projet fournit un script Python pour générer automatiquement des packs d'histoires Telmi à partir de fichiers MP3 issus de podcasts.

## Point d'entrée habituel — update.py + podcasts.json

Depuis le 2026-10-15, la routine est `python3 update.py`. Le script lit `podcasts.json`, télécharge les nouveaux épisodes de chaque pack et régénère **uniquement** les packs qui ont changé, sans question interactive. À la fin, il liste les ZIP à réimporter dans Telmi Sync. Options : `--dry-run` (montre les épisodes retenus et ceux à télécharger, sans rien télécharger — l'outil pour régler un filtre), `--force` (régénère même sans nouvel épisode), des mots en argument (ne traite que les packs dont le titre, ou celui d'une de leurs sections, les contient), `--data DIR` (dossier des MP3 et des packs, voir « Données » ci-dessous), `--add [URL]` (ajoute un pack : recherche Radio France, URL radiofrance.fr ou flux RSS), `--intro SECONDE <pack> [--from MP3]` (enregistre le générique et coupe les pubs qui le précèdent), `--install <carte SD>` (copie les packs absents ou plus récents dans `Stories/`).

### Données (MP3, ZIP, `_pack/`) — sur le NAS, pas dans le dépôt

Depuis le 2026-10-16, les données vivent dans le dataset TrueNAS `tank/media/stories` (sous-dossier `telmi/`, ~15 Go). Le Mac y accède par le partage SMB `Media` : `/Volumes/Media/stories/telmi`, qui est le défaut de `--data`. La variable `TELMI_DATA` permet de changer ce défaut. Le dépôt ne garde que le code, `podcasts.json`, `intros/` et `piper_models/`.

**`podcasts.json` et `intros/` y vivent aussi depuis le 2026-12-21** (`use_data`), pour que le Mac et Harbour partagent la même configuration. Les chemins `"intro"` du JSON sont relatifs à ce dossier. Au premier lancement sur un dossier sans `podcasts.json`, celui du dépôt est copié, avec les `intros/*.wav` absents. Les copies du dépôt sont à supprimer une fois la migration faite sur le NAS. `.update.lock`, créé en exclusif (pas de `flock`, peu fiable à travers SMB et NFS), empêche deux `update.py` simultanés. Celui qui le tient le rafraîchit toutes les 30 s ; sans signe de vie depuis 10 min, il est abandonné (`lock_text` le voit libre, `UpdateLock` le remplace). Si un autre l'a repris entre-temps, `update.py` s'arrête (`on_lost`). `web.py` retire tout de suite celui d'un `update.py` tué sous ses yeux (`wait_update`). `--dry-run` ne le prend pas.

### Harbour — Dockerfile, docker-compose.yml, nightly.sh

Le dépôt est monté en sous-module dans homelab (`host-harbour/telmi-podcasts`). `nightly.sh` lance `update.py` chaque jour à `TELMI_HOUR` (5 h, après les snapshots et le scrub du NAS) et écrit `logs/update-AAAA-MM-JJ.log` dans le dossier de données (90 jours gardés). Tout ce qui est propre au Mac est réglable par variable d'environnement, avec le Mac comme défaut :

- `TELMI_PIPER` : binaire `piper`. Sinon celui de `~/Library/Python/3.9/bin`, sinon celui du `PATH` ;
- `TELMI_MODELS` : dossier du modèle Béatrice (`.onnx` + `.onnx.json`). Dans le conteneur, `/data/piper_models` sur le NAS ;
- `TELMI_FONT` : police du cartouche. Helvetica n'existe que sur macOS, d'où Liberation Sans Bold dans le conteneur ;
- `TELMI_TTS_CACHE` : cache des voix. Dans le conteneur, `/data/.cache/tts`. La clé ne dépend que du nom du modèle et du texte, donc le cache du Mac s'y recopie tel quel.

### Backoffice — web.py, web.css

Second service du `docker-compose.yml` (`telmi-podcasts-web`), même image. Bibliothèque standard seulement (`http.server`), pages rendues côté serveur. Il importe `update.py` au lieu de recopier sa logique.

- **Aucune authentification** : c'est Authelia devant (vhost `telmi.*` dans homelab). Les POST d'un autre site sont refusés (`same_origin`). Les adresses de flux doivent être en http(s), car `urllib` lirait aussi `file://`.
- **Couper une pub** (`/episode/<uuid>/<n° de section>/<clé>`, `cut.js`, seul JavaScript du site) : on repère le début à l'écoute, `cut_manually` coupe sous le verrou d'`update.py`. L'épisode d'avant la coupe est gardé dans `.originaux/<dossier>/<clé>.mp3` pour pouvoir annuler (à vider à la main si ça grossit). La clé vient de `match_key`, donc elle ne change pas quand les fichiers sont renumérotés. Le tag `telmi_intro` « manuel … » n'est jamais réexaminé.
- Le pack n'est pas refait à chaque coupe : `update.py` régénère tout pack dont un MP3 est plus récent que son ZIP (`retouched`), donc à la mise à jour suivante. Le lecteur audio a besoin des requêtes `Range` (`send_audio`).
- **Rangement** (`sort_episode`) : `/ranger`, `/laisser`, `/exclure`, `/remettre-episode`. Les choix sont des titres complets dans la section concernée de `podcasts.json` : `added_titles` (rangé ou laissé ici), `moved_titles` (parti ailleurs), `excluded_titles`. `select_episodes` (update.py) les applique après les mots-clés, en comparant par `title_key`. Le MP3 est déplacé tout de suite (vers l'autre section, avec son original coupé, ou vers `.exclus/<dossier>/`), et `"rebuild": true` sur le pack force sa régénération, puis disparaît. On ne range qu'entre sections de même source : ailleurs, la mise à jour ne retrouverait pas l'épisode dans le flux.
- **Sections** (`/sections/<uuid>`, `/section/<uuid>/<n°|nouvelle>`, `/section-supprimer/...`). `draft_section` et `without_section` calculent le pack modifié sans rien toucher (l'aperçu et l'enregistrement passent par le même code), `plan_moves` compare les épisodes retenus avant et après et en déduit les déplacements, `change_sections` les fait sous le verrou, avec retour arrière en cas d'erreur, et refuse si les sections ont changé depuis l'affichage (`sections_state`).
  - Le dossier d'une section ne change pas avec son titre. Les dossiers des sections supprimées restent dans `old_folders`, pour retrouver leurs épisodes mis de côté.
  - Un épisode pris par une nouvelle section quitte l'ancienne (`moved_titles`), et y revient s'il quitte la nouvelle (`release`). ⚠️ Cela vaut pour les épisodes présents au moment d'enregistrer : un futur épisode qui correspond aux mots-clés de deux thèmes sera dans les deux.
  - `"manual": true` : section sans mot-clé, composée à la main. `"quiet": true` : section « reste » sans alerte « À ranger », créée quand on découpe un pack ou une section qui prenait tout.
  - `taken_by_siblings` : un épisode sorti d'un thème (`moved_titles`) retourne au reste, un épisode exclu non.
- « À ranger » vient de l'état des dossiers (section `others`, titre absent de `added_titles`), pas des journaux : l'alerte reste tant qu'on n'a pas choisi.
- ⚠️ Sortir un titre long d'un dossier peut supprimer une collision de noms tronqués, et changer le nom attendu de l'épisode jumeau : `adopt_renamed` renomme son fichier, sinon il serait téléchargé en double.
- **Génériques** (section « Pub du début » en bas de la page d'un pack, `intro_block`) : écoute, nombre d'épisodes reconnus, retrait (le WAV est gardé). L'ajout se fait depuis la page d'un épisode, pour sa section ou toutes celles du pack.
- **Ajout** (`/ajouter`) : `apple_feed` traduit un lien Apple Podcasts en flux RSS par l'API lookup d'iTunes. `common_ending` propose la fin commune à 80 % des titres. Les images d'un podcast pas encore ajouté passent par `/pochette` (la CSP n'autorise que nos images) ; le choix n'apparaît que si l'image du dernier épisode est différente.
- **Pochette choisie** (`/titres/<uuid>`, `cover_picker`, `cover_options`) : la page propose les images des sources et des épisodes, et n'en renvoie que la clé (jamais une adresse). L'image, choisie ou importée, est refaite en JPEG (`clean_cover`) dans `.couvertures/<uuid>-<empreinte>.jpg`, dont le nom va dans `"cover"` ; `chosen_cover` (update.py) la fait passer avant tout, packs à sections compris. `cover.js` réduit l'image avant l'envoi : le vhost swag refuse plus de 1 Mo (`client_max_body_size`), et `MAX_UPLOAD` suit cette limite. `cover_url` change l'adresse des vignettes quand la pochette change (cache d'une heure).
- **`title_cut` et émojis** (`short_title`, generate_pack.py) n'agissent que sur les titres écrits et lus par la boîte. Les noms de fichiers, les mots-clés et `title_key` gardent le titre du flux : ne pas les raccourcir, sinon tout serait retéléchargé.
- **Il ne supprime jamais un MP3 ni un pack.** Retirer un pack déplace son entrée de `podcasts.json` vers `podcasts.retires.json`, uuid compris.
- Une mise à jour lancée depuis la page est un `update.py` en sous-processus, avec le même verrou et un journal `logs/update-AAAA-MM-JJ-HHMMSS.log`.
- Les résumés et « À regarder » (7 jours) viennent de **l'analyse du texte des journaux** (`parse_log`) : changer un `print` d'`update.py`, `intro.py` ou `download_podcast.py` peut la casser. Une pub signalée disparaît quand le tag `telmi_intro` du MP3 n'indique plus « introuvable ».
- Les nouveaux épisodes d'une source sans générique (« Encore une histoire ») passent par le contrôle de durée (`lengths.py`), qui les remplace ou les signale « Annonce possible ».
- `update.py` écrit `podcasts.json` par remplacement atomique et sort proprement sur SIGTERM (verrou retiré).
- **Mémoire** : le conteneur est limité à 1 Go. Ne jamais garder les pochettes de tout un pack (614 Mo pour Wild : `update.py` tué le 2026-12-22, verrou resté en place). `_build` les relit une par une. Un journal qui s'arrête net, sans erreur : chercher `oom-kill` dans `journalctl -k` sur Harbour.

Si le dossier n'existe pas, `update.py` **s'arrête** au lieu de le créer. Partage non monté = `/Volumes/Media` absent : créer le dossier ferait écrire les MP3 sur le disque local sans qu'on le voie. Pour monter le partage : Finder → ⌘K → `smb://192.168.81.12/Media`.

Une entrée de `podcasts.json` décrit **un pack**, pas un podcast :

- `title` : titre du pack, lu en TTS. Il donne aussi le nom du dossier MP3 (`safe_folder_name`) et du ZIP (`pack_slug`).
- `radiofrance` (id d'émission) **ou** `rss` (URL de flux) : la source.
- `include` / `exclude` (optionnels) : filtre sur le titre de l'épisode. Un épisode est gardé si son titre contient au moins un mot d'`include` (ou si `include` est vide) et aucun mot d'`exclude`. La comparaison ignore la casse, les accents et les espaces insécables. Plusieurs packs peuvent filtrer la même source, qui n'est alors lue qu'une fois par exécution. Exemple : « Encore une histoire » (flux Acast, hors Radio France) alimente « Pierrot et Poupouche » et « Le Petit Nicolas ».
- `question`, `folder` (optionnels) : question du menu, nom du dossier MP3.
- `sections` (à la place de la source) : liste de sous-packs `{title, radiofrance|rss, include?, exclude?, folder?}`. Le pack devient un menu à deux niveaux (section, puis épisode), généré par `build_grouped_pack`. Chaque section garde son propre dossier MP3, et le pack est créé dans `--data`. Le titre de la section est retiré du début des titres d'épisodes (`strip_section_prefix`). La couverture du pack vient de l'image officielle du flux si toutes les sections ont la même source (`show_cover`), sinon du `title.png` de la première section, l'image de chaque section du `title.png` de son dossier, avec un cartouche. Une section `"others": true` reçoit les épisodes de sa source qu'aucune autre section du même pack (et de la même source) n'a retenus (`taken_by_siblings`). C'est le filet pour les nouveaux épisodes qu'aucun filtre ne prévoit : surveiller qu'elle ne grossisse pas, et ajouter les mots-clés au bon thème le cas échéant. Une section vide est simplement omise du pack. `update.py` signale en fin d'exécution les épisodes arrivés dans une section `others` dont le dossier existait déjà (pas au premier téléchargement, où ils sont attendus). `"latest": N` sur un pack à sections : section « Nouveautés » en index 0 (`LATEST_TITLE`), qui reprend les N épisodes les plus récents d'après le tag ID3 `TDRC` (`extract_date`). Ses stages pointent vers les fichiers `sK_epJ.*` des vraies sections, décalées de 1 (`refs` dans `generate_nodes`), donc aucun fichier n'est dupliqué. Regroupés depuis le 2026-10-15 : « Les Bestioles » (7 séries), « Mini vulgaire » (2), « Les aventures de Tina » (4 saisons). Ajoutés le 2026-10-16 depuis Telmi Sync :
  - « La Grimm Académie » : une section par saison (`include: ["sNN - ep"]`) et « Épisodes spéciaux » en `others`, bandes-annonces exclues ;
  - « Wild, le podcast animalier » (~1 épisode par semaine) : 8 groupes d'animaux (mer, oiseaux, insectes, reptiles, préhistoire, maison et ferme, forêts et montagnes, bout du monde). Chaque groupe a un **dictionnaire généreux** de noms d'animaux, y compris d'animaux pas encore traités, pour que les futurs épisodes se classent seuls. « Rencontres et épisodes spéciaux » est en `others` (interviews, questions des auditeurs, Noël…). Pièges de sous-chaînes rencontrés : `ours` ⊂ oursin/bourdon, `lion` ⊂ millions, `hippo` ⊂ hippocampe, `corb` ⊂ corbeau, `lama` ⊂ flamant, `cerf` ⊂ cerf-volant. D'où les mots plus longs (`ours noirs`, `le lion`, `hippos`) et les `exclude`. **Toujours vérifier les doublons et les non-classés après une modification du dictionnaire.** Un essai par les descriptions RSS a échoué : elles ne nomment pas le groupe (« mammifère », « oiseau »…). Le regroupement par année a été écarté.
  - « Les Odyssées » (France Inter, 195 épisodes) : 9 thèmes classés à la main par mots-clés, et « Autres histoires » en `others`. Elle est vide aujourd'hui : les doublons (1001 nuits republiées seules, Louis XIV) et les bandes-annonces sont exclus. Ces packs ont de nouveaux UUID : les 13 anciens packs sont à supprimer de la boîte à la main (leurs UUID restent dans les anciens ZIP).
- `uuid` : **fixe** pour toute la vie du pack (généré au premier lancement si vide). Les 18 packs d'origine ont repris l'UUID de leur ZIP existant.
- `version` : dernière version générée (0 = jamais générée), incrémentée à chaque génération et réécrite dans le JSON.

Quand un pack est filtré, sa couverture (`title.png`) vient de l'épisode retenu le plus récent plutôt que du podcast entier.

⚠️ **À vérifier sur la console :** d'après le code de Telmi Sync (voir --install ci-dessous), un même UUID avec un même titre remplace bien le pack sur la carte au lieu de le dupliquer. Ça reste à constater sur la Miyoo, ainsi que le comportement de la bibliothèque de Telmi Sync à l'import d'un ZIP de même UUID.

### Pubs — intro.py

`--intro` enregistre 5 s du générique en WAV 8 kHz dans `intros/<titre>.wav` (versionné) et écrit `"intro"` sur le pack ou la section. Ensuite, à chaque `update.py`, `trim_folder` cherche ce générique dans les 180 premières secondes de chaque MP3 (énergie de 31 bandes par trame de 50 ms, corrélation normalisée, seuil 0,8) et coupe sans réencodage tout ce qui précède, moins une marge de 0,3 s. Chaque MP3 examiné reçoit un tag `TXXX:telmi_intro` (empreinte de la référence + position, ou « introuvable »), pour ne jamais être réanalysé ni recoupé. Mesures du 2026-10-15 sur « Le Petit Nicolas » : score de 0,998 sur le générique, 0,54–0,57 ailleurs, générique trouvé à 32 s ou 45 s selon la pub. La corrélation est très sensible au calage (0,74 décalé d'une demi-trame), d'où la recherche sur 5 calages de 10 ms. Conséquence : un fichier déjà coupé ne re-score que ~0,74 à 0 s. C'est sans importance grâce au tag.

**Depuis le 2026-12-22 :**
- **Plusieurs génériques par source** : `"intro"` est un chemin ou une liste (`intro_refs`). `--intro` et le backoffice en **ajoutent** un, dans un nouveau fichier horodaté.
- **Épisode qui commence en plein générique.** La plateforme livre certains épisodes sans pub et amputés du début du générique (3 s pour la Grimm Académie, 10 s pour Wild), donc l'extrait de 5 s n'y est pas et l'épisode était signalé à tort. À côté de chaque `X.wav`, `X.suite.wav` contient les 20 s qui suivent le début du générique. Si l'extrait est introuvable, on cherche des morceaux de 5 s de cette suite en tête d'épisode : trouvés plus tôt que leur place normale, ils prouvent que l'épisode commence en plein générique, donc « pas de pub » et aucune coupe. Vérifié sur les 14 « introuvables » du NAS : 10 résolus (6 Grimm, 4 Wild), aucun faux positif sur les épisodes d'autres podcasts. ⚠️ Prendre la suite dans un épisode **récent** : celle de la saison 2 de la Grimm Académie ne reconnaît pas la saison 9.
- **Ce qui est réexaminé** (`Intros.checked`) : seulement les épisodes sans tag, et les « introuvables » quand la liste des génériques ou leurs suites changent (empreinte `signature` dans le tag). Un épisode reconnu ou réglé à la main ne l'est plus jamais.
- `_mark` garde la date du fichier : seule une vraie coupe fait régénérer le pack.

**Annonces hors du début (`lengths.py`, 2026-12-23).** La durée du flux RSS est celle de l'épisode sans pub : un MP3 propre fait en général 0 à 1,5 s de plus. Le reste est le plus souvent inséré par la plateforme. Sur 5 épisodes vérifiés par podcast, la Grimm Académie (~65 s), Wild (~32 s) et « Encore une histoire » (~28 s) avaient une annonce **à la fin**, invisible pour `intro.py` ; l'écart médian de leurs autres fichiers est du même ordre.

- Tous les épisodes RSS du pack sont contrôlés à chaque mise à jour, anciens compris, dans la limite de `TELMI_REPAIR_MINUTES` (60). L'épisode remplacé n'est pas gardé dans `.originaux`.
- Une copie neuve n'est acceptée que si sa durée est à 3 s près celle du flux, par l'une de ces voies : aucune pub ; pub du début coupée par générique ou témoins ; sinon, épisode actuel retrouvé dans la copie avec un décalage constant (`find_offset`).
- Tags : `telmi_intro` « duree … » sur un épisode remplacé, `telmi_duree` « essais secondes » sur un épisode encore trop long. « manuel 0 » (vérifié à l'écoute) n'est jamais retéléchargé.
- ⚠️ Acast sert souvent la même annonce plusieurs fois de suite : réessayer un autre jour, pas en boucle.
- ⚠️ Durées fausses dans le flux : certains Petit Lapin et « Tous au dojo » (Merci Rémi, +13 s). Plus court que prévu n'est jamais traité.
- ⚠️ Un même titre peut désigner deux versions (« Pierrot et Poupouche réclament un chien », 363 et 294 s) : c'est la plus récente qui compte, comme dans `dedupe_episodes`.

**État des pubs par podcast (relevé du 2026-10-17)** :

| Podcast | Pub | Mesure |
|---|---|---|
| Pierrot et Poupouche | oui, 17 à 61 s | par témoins depuis le 2026-12-22 (`witness_rss`) |
| La Grimm Académie | oui, ~51 à 63 s | générique à 61 s dans « Les Sottais du sommet S06-EP06 » |
| Wild | oui, 27 à 53 s | générique à 32,5 s dans « Les chèvres » |
| Le Petit Nicolas | oui | par témoins depuis le 2026-12-22 (`witness_rss`) |
| Encore une histoire (pack de séries) | oui, 25 à 31 s, deux spots d'environ 14 s | **pas de générique de série** : l'histoire commence juste après la pub. Coupé une fois pour toutes, voir ci-dessous |
| Belette et Ernest, À l'écoute !, Petit Lapin | non | vérifié à l'écoute |
| Les Odyssées, Les Zinstrus (Radio France) | non | vérifié à l'écoute |

Méthode, sans rien écouter :
- comparer un même épisode téléchargé à deux dates (copie du NAS contre copie Telmi Sync de `stories/sauvegarde-sd/`) ;
- le premier passage commun aux deux copies marque le début du contenu, et ce qui le précède est de la pub (les pubs changent d'un téléchargement à l'autre) ;
- ⚠️ ne pas comparer deux épisodes téléchargés **le même jour** : ils portent souvent la même pub, qu'on prendrait pour le générique ;
- faire valider ensuite à l'écoute, avec un extrait « partie qui serait coupée » et un extrait « début après la coupe ».

⚠️ **Un seul générique par source ne suffit pas : il a changé au fil des saisons.** Avec la référence actuelle, on ne le trouvait que dans 42 épisodes sur 70 de la Grimm Académie (les saisons 1 à 5 en ont un autre) et dans 97 sur 219 de Wild. Ces anciens épisodes ont été **coupés une fois pour toutes, à la main** :
- Wild : 111 épisodes à 32,5 s, la même pub dans tous ;
- Grimm Académie : 27 épisodes, position mesurée par comparaison avec la copie de la carte ;
- Pierrot et Poupouche : 2 épisodes, autre version du générique.

**Encore une histoire (2026-10-18)** : les 121 épisodes ont été téléchargés le même jour, donc portent la même pub. Méthode : comparer chaque épisode, à la même position, à des épisodes d'*autres* séries ; la partie commune est la pub. 104 coupes mesurées ainsi (échantillon de 6 validé à l'écoute) et 17 mesurées à l'écoute (25 à 31 s, ou pas de pub). Tags : « sans-ref <t> coupe manuelle » ou « sans-ref pas de pub ». Un générique de référence pris juste après la coupe n'est retrouvé dans aucun autre épisode, sauf pour Les Primaires : ces séries n'ont pas de générique. ⚠️ **Les nouveaux épisodes (Floutch, Le voyage dans le temps, Chili… sont en cours) ne sont donc pas coupés automatiquement** : il faudra mesurer leur pub, en comparant à un épisode d'une autre série téléchargé le même jour, ou à l'écoute.

Coupes automatiques et ponctuelles **validées à l'écoute le 2026-10-18**, sur 12 extraits (Pierrot, Grimm, Wild). Leur tag `TXXX:telmi_intro` porte l'empreinte de la référence et la mention « coupe manuelle », donc `trim_folder` ne les reprend pas. Laissés intacts : 6 épisodes de Wild sans pub, 5 de Wild au découpage incertain et 1 de la Grimm Académie sans copie sur la carte (marqués « introuvable »). Les nouveaux épisodes portent le générique actuel et sont coupés automatiquement. Si un générique change à nouveau, l'alerte « ⚠ générique introuvable » apparaîtra pour chaque nouvel épisode : réenregistrer alors le générique avec `--intro`.

### Installation sur la Miyoo — --install

Lu dans le code de Telmi Sync (`StoryTransfer.js`, `Helpers/Stories.js`) : le transfert vers la console n'est qu'une copie du dossier décompressé du pack dans `<carte>/Stories/<catégorie>_<âge>_<titre>_<uuid>` (`generateDirNameStory` : accents retirés, caractères hors `[a-zA-Z0-9-.]` → espace, 32 caractères max par morceau). Telmi Sync renomme à ce format les dossiers qu'il trouve sur la carte. `install_packs` reproduit ce nom (`telmi_dir_name`). Il copie via un dossier temporaire avec `shutil.copyfile`, pour éviter les fichiers `._` de macOS, puis supprime les dossiers de même UUID. Côté carte, un même UUID et un même titre donnent donc bien un **remplacement**, pas un doublon. Ce n'est pas encore vérifié sur la console elle-même.

### Copie depuis le backoffice — page « Cartes »

Le navigateur fait la copie (`card.js`, File System Access API : Chrome et Edge seulement, en https ou sur localhost). `web.py` ne voit jamais la carte ; il dit quoi copier (`/cartes.json`, `/carte-pack/<uuid>`) et sert les fichiers (`/carte-fichier/<uuid>/<version>/<dossier>/<nom>`).

- **Noms tirés du contenu.** Sur la carte, les sons et images d'un pack s'appellent `<empreinte>.mp3` / `.png`, et `card_plan` réécrit `nodes.json` avec ces noms (Telmi OS accepte n'importe quel nom : lu dans `stories_reader.h`). Un nouvel épisode décale tous les `epN.mp3` du pack généré, mais pas les noms sur la carte : on ne copie que lui. L'empreinte (`fingerprint`) porte sur la taille et trois morceaux de 64 Ko, pas sur le fichier entier.
- **Ordre d'écriture** : sons et images absents, `title.*` et `cover.png`, `nodes.json`, suppression des fichiers que le menu ne cite plus, suppression des autres dossiers de même uuid, puis `metadata.json`. La version n'est donc à jour que si tout est là. ⚠️ Telmi OS liste **tous** les dossiers de `Stories/`, même cachés : pas de dossier temporaire à cet endroit. Un nouveau pack à moitié copié apparaît dans le menu sans marcher.
- **Compatible avec `--install`** : même nom de dossier et même règle de version. Après l'un, l'autre voit la carte à jour. `--install` recopie toujours un pack entier.
- La carte porte `.telmi-podcasts.json` à sa racine (identifiant, nom, packs décochés). `.cartes.json`, dans les données, garde la date et les versions de la dernière copie.
- Rien n'est servi pendant une mise à jour ni si le pack a été refait depuis la demande : réponse 409, dont le texte est affiché tel quel.
- La session Authelia dure 1 h au plus : au-delà, la page demande de se reconnecter et la copie reprend.
- La CSP a besoin de `connect-src 'self'` pour les `fetch` de `card.js`.

## Génération d'un pack — generate_pack.py

`generate_pack.py` — prend un dossier de MP3 en entrée et produit un pack Telmi complet (dossier + ZIP).

```bash
python3 generate_pack.py /chemin/vers/dossier_mp3
```

Le script pose deux questions interactivement :
1. **Titre du pack** — suggestion : nom du dossier
2. **Question du menu** — suggestion : "Quelle histoire veux-tu écouter ?" (défaut utilisé si on appuie sur Entrée)

Le travail est fait par `build_pack(input_dir, pack_title, menu_question, pack_uuid, version)`, appelée sans question par `update.py`. En mode interactif, sans `pack_uuid`, un nouvel UUID est tiré à chaque fois : Telmi y voit un nouveau pack. Le dossier `<titre>_pack/` est **vidé** avant chaque génération, pour qu'un épisode retiré ne reste pas dans le ZIP.

## Ce que le script génère

```
<nom_pack>_pack/
├── title.png          # Image du pack affichée par la boîte — 640×480, sans cartouche
├── cover.png          # Pochette carrée — 512×512 (« image » de metadata.json)
│                      # Utilise title.png du dossier source si présent, sinon ID3 du 1er épisode
├── title.mp3          # TTS du titre du pack
├── metadata.json      # Titre, UUID, image, version, age
├── nodes.json         # Structure de navigation (menu + épisodes)
├── audios/
│   ├── menu.mp3       # TTS de la question du menu ("Quelle histoire veux-tu écouter ?")
│   ├── ep0.mp3        # Contenu épisode 0 (copie du MP3 source)
│   ├── ep0_title.mp3  # TTS du titre épisode 0 (navigation)
│   ├── ep1.mp3
│   └── ep1_title.mp3
└── images/
    ├── menu.png       # Image menu — 640×480, sans cartouche
    ├── ep0.png        # Image épisode 0 — 640×480, pochette ID3 + cartouche titre en bas
    └── ep1.png
<nom_pack>.zip         # ZIP prêt à importer dans Telmi Sync
```

## Images

- **`title.png`** (image du pack) : **640×480**, image brute sans cartouche. **`cover.png`** : 512×512, la pochette, référencée par `"image"` dans `metadata.json`. Bug corrigé le 2026-10-17 : `title.png` était en 512×512 et s'affichait mal sur la boîte. Le format a été relevé sur les packs Telmi Sync de la carte : 640×480 sur les 115 packs Lunii convertis, `cover.png` en 512×512 sur les packs RSS. Telmi Sync étire la pochette carrée en 640×480. Nous aussi jusqu'au 2026-12-22 ; depuis, `fit_image` la garde carrée, centrée, avec des côtés floutés. Dans les images à cartouche, elle tient au-dessus du titre, et un titre long est écrit plus petit pour ne pas déborder.
- **`LOOK`** (generate_pack.py) : à augmenter quand l'aspect des packs change. `update.py` le compare au champ `look` de chaque pack et refait une fois ceux qui diffèrent, donc **tous** : ils seront recopiés en entier sur les cartes.
- **`menu.png`** : 640×480, image brute sans cartouche
- **`epN.png`** (épisodes) : 640×480, pochette avec cartouche blanc en bas (~17% hauteur) + titre en Helvetica Bold 32px
- **Fallback** : gris uni si aucune pochette disponible
- Si un fichier `title.png` est présent dans le dossier source (ex: téléchargé par `download_podcast.py`), il est utilisé comme couverture du pack. Sinon, l'image ID3 du premier épisode est utilisée.

## Navigation (nodes.json)

Structure menu avec sélection d'épisode :

1. Démarrage → joue `menu.mp3` (question du menu), autoplay → action `episodes`
2. Action `episodes` → liste les stages `ep0_choice`, `ep1_choice`... (l'utilisateur navigue)
3. Chaque `epN_choice` joue `epN_title.mp3` (titre de l'épisode)
   - OK → joue l'épisode (`epN_content`)
   - HOME → retour au menu (`start`)
4. `epN_content` joue `epN.mp3`, autoplay → liste des épisodes positionnée sur le **suivant** (`index: N+1`)
5. HOME pendant un épisode → liste des épisodes positionnée sur **l'épisode en cours** (`index: N`)
6. HOME depuis le menu → action `end` (quitter le pack)

Pack à sections : le menu mène à l'action `sections` (stages `sN_choice`, image `sN.png`, audio `sN_title.mp3`), puis OK → `sN_episodes`. Les épisodes sont préfixés `sN_` (`s0_ep3_choice`, `play_s0_ep3`, `s0_ep3.mp3`…). Depuis la liste des épisodes, HOME → `sections` à l'index de la section. Sans sections, les noms restent ceux ci-dessous.

### Format exact des nodes.json

```json
{
  "startAction": {"action": "start", "index": 0},
  "inventory": [],
  "stages": {
    "menu": {
      "image": "menu.png",
      "audio": "menu.mp3",
      "ok": {"action": "episodes", "index": 0},
      "home": {"action": "end", "index": 0},
      "control": {"ok": true, "home": true, "autoplay": true}
    },
    "ep0_choice": {
      "image": "ep0.png",
      "audio": "ep0_title.mp3",
      "ok": {"action": "play_ep0", "index": 0},
      "home": {"action": "start", "index": 0},
      "control": {"ok": true, "home": true, "autoplay": false}
    },
    "ep0_content": {
      "image": null,
      "audio": "ep0.mp3",
      "ok": {"action": "episodes", "index": 1},
      "home": {"action": "episodes", "index": 0},
      "control": {"ok": true, "home": true, "autoplay": true}
    }
  },
  "actions": {
    "start": [{"stage": "menu"}],
    "episodes": [{"stage": "ep0_choice"}, {"stage": "ep1_choice"}],
    "play_ep0": [{"stage": "ep0_content"}],
    "end": []
  }
}
```

Points clés : `startAction` est un objet `{action, index}`, `ok`/`home` des stages sont des objets séparés (pas dans `control`), `control` ne contient que des booléens, `actions` est un tableau d'objets `{"stage": "..."}`. Les stages de contenu (lecture du MP3) utilisent `"image": null` pour afficher un écran noir. Format découvert en lisant la doc wiki et en inspectant un pack généré par Telmi Sync.

## Format Telmi

- **Audio** : MP3, 44100 Hz, débit constant 64–192 kbps
- **Images scènes** : PNG 640×480 px
- **Images inventaire** : PNG 128×128 px (non utilisé ici)
- **Image du pack** (`title.png`) : PNG 640×480 px ; **pochette** (`cover.png`, `"image"` de `metadata.json`) : PNG 512×512 px
- Les chemins audio dans `nodes.json` sont relatifs à `/audios/`
- Les chemins image dans `nodes.json` sont relatifs à `/images/`
- `title.png` et `title.mp3` sont à la racine du pack

## TTS — Voix Béatrice

Voix utilisée par Telmi Sync, fichier ONNX inclus dans l'application.

- **Moteur** : Piper TTS (`piper-tts` pip)
- **Binaire** : `~/Library/Python/3.9/bin/piper`
- **Modèle** : `piper_models/fr_FR-beatrice.onnx` (copié depuis `/Applications/Telmi Sync.app/Contents/Resources/extraResources/piper/voices/`)
- **Config** : `piper_models/fr_FR-beatrice.onnx.json`
- Conversion WAV → MP3 via `ffmpeg` (44100 Hz, 128k CBR)

Il existe aussi `fr_FR-dantsu.onnx` (voix masculine) dans le même dossier de l'app.

Cache TTS : `~/Library/Caches/telmi-tts/<sha1(modèle + texte)>.mp3`. Un même titre n'est synthétisé qu'une fois : les régénérations (changement d'ordre, pubs coupées, nouvelle image) ne refont plus des centaines de synthèses identiques. Le cache se vide sans risque, il se reconstruit au besoin.

## Métadonnées MP3 utilisées

- `TIT2` → titre de l'épisode (affiché dans le cartouche et lu en TTS)
- `APIC` → pochette de l'épisode

Les fichiers MP3 doivent avoir ces tags ID3 corrects avant d'être passés au script. Le script trie les MP3 par ordre alphabétique — nommer les fichiers avec un préfixe numérique (`01_`, `02_`...) pour garantir l'ordre.

## Dépendances

```bash
pip3 install mutagen Pillow piper-tts gtts numpy
# ffmpeg via homebrew
brew install ffmpeg
```

Versions testées : Python 3.9, mutagen 1.47, Pillow 11.3, numpy 2.0.2, piper-tts 1.4.2, ffmpeg 8.1.1

## Script de téléchargement — download_podcast.py

Télécharge les épisodes d'un podcast (Radio France ou flux RSS) et les convertit en MP3 avec tags ID3. Sert de bibliothèque à `update.py` (`radiofrance_episodes`, `rss_episodes`, `filter_episodes`, `sync_folder`), et s'utilise aussi seul :

```bash
python3 download_podcast.py                   # mode recherche interactif (Radio France)
python3 download_podcast.py <URL>             # URL radiofrance.fr, sinon traitée comme un flux RSS
python3 download_podcast.py <URL> <dossier>   # URL + dossier de sortie personnalisé
```

### API Radio France

- **Base** : `https://api.radiofrance.fr/v1`
- **Headers** : `Accept: application/x.radiofrance.mobileapi+json`, `User-Agent: AppRF`, `x-token: 9ab343ce-cae2-4bdb-90ca-526a3dede870`
- **Recherche** : `GET /stations/search?value={query}&include=show` → `data[].resultItems.{id, title, stationId}`
- **Épisodes** : `GET /shows/{showId}/diffusions?filter%5Bmanifestations%5D%5Bexists%5D=true&include=show&filter%5BstartTime%5D%5Blt%5D={timestamp}` — pagination par date (100 par page), on passe le timestamp du plus ancien épisode de la page précédente
- **Audio** : `GET /manifestations/{id}` → `data.manifestations.{url, type, isDownloadable}` — préférer `type == "complet"`
- **Image** : `GET /services/embed/image/{visual_uuid}?preset=568x568` — utiliser `square_banner` en priorité dans `diffusions.visuals[]`

### Flux RSS

- Épisodes = `channel/item` avec un `enclosure` ; date = `pubDate` ; image = `itunes:image` de l'item, à défaut celle du channel.
- L'audio est reconverti comme pour Radio France (MP3 128k CBR 44100 Hz exigé par Telmi), même s'il est déjà en MP3.
- Pour trouver le flux d'un podcast hors Radio France : `https://itunes.apple.com/lookup?id=<id Apple Podcasts>` → `feedUrl`.

### Comportement

- Tri antichronologique : épisode le plus récent = `01_`
- Nommage : `{num}_{safe_title}.mp3`
- Dossier de sortie : nom du podcast avec espaces (ex: `Les Zinstrus/`)
- Reprise : un épisode est « déjà là » si un MP3 du dossier a le même nom une fois le préfixe numérique retiré (`match_key`), puis les fichiers sont renumérotés après ajout. La comparaison est **exacte** : l'ancienne recherche par sous-chaîne confondait un titre avec un autre plus long qui le contenait. Elle normalise deux pièges rencontrés le 2026-10-15 sur les dossiers existants :
  - certains noms de fichiers ont leurs accents **décomposés (NFD)**, selon l'outil qui les a créés ou renommés ;
  - Radio France **retouche la typographie** d'anciens titres (un espace devenu insécable) ;
  - sans cette normalisation, ces épisodes étaient retéléchargés en double.
- **Titre qui commence par un nombre** (« 10. Qui apprivoise qui » → `01_10_Qui_apprivoise_qui.mp3`). Le préfixe d'ordre `NN_` ne se retire que du nom de *fichier* (`match_key(..., numbered=True)`), jamais du nom tiré du titre (`numbered=False`). Bug corrigé le 2026-10-17 : le « 10 » du titre était retiré aussi, aucun fichier ne correspondait, et Belette et Ernest ainsi que 2 épisodes de Wild auraient été retéléchargés à chaque lancement.
- **Collision de noms tronqués.** `safe_name` coupe à 60 caractères, donc deux titres longs qui ne diffèrent qu'à la fin (« Nancy Wake, une résistante au service de la France - Épisode 1 / 2 », « Christophe Colomb … (1er / 2e épisode) ») donnaient le même fichier. Un seul des deux était gardé, sans erreur. `assign_stems` ajoute alors un suffixe `_<sha1 6 car.>` tiré du titre complet, **uniquement aux titres en collision**, pour que les fichiers déjà téléchargés gardent leur nom. Deux titres identiques à la ponctuation près restent un seul épisode : ce sont de vrais doublons du flux (« Les magiques Rennes de Noël » / « … ! » dans Wild).
- **Pack « Encore une histoire »** (ajouté le 2026-10-18), une sélection de séries du flux Acast (600 épisodes, dont environ 350 histoires isolées) :
  - 15 sections, une par série choisie, avec `order: episode` et `latest: 10`. Les vacances extraordinaires (4 saisons) et Chili (2 saisons) ont une section par saison, car `episode_order` place les blocs de saisons du plus récent au plus ancien ;
  - les « COMPLET », « Intégrale » et « REDIFF » sont exclus pour éviter les doublons ;
  - Les Primaires : seule la version de 2026 (EP01–05) est gardée ;
  - Bolduc a sa propre section, sans les compilations, l'interview ni le spectacle ;
  - « Histoires de Noël » regroupe l'atelier secret du Père Noël, La révolution de Noël et les 2 Noël de Koolaya.

  Pierrot et Poupouche et Le Petit Nicolas restent des packs à part. Depuis le 2026-12-22, ils suivent **leur propre podcast** (plus complet : 64 et 72 épisodes, contre 14 et 7 repris dans « Encore une histoire »). Le Petit Nicolas a quatre sections, avec « Autres contes » en section « reste ». Leur générique n'y est pas celui de `intros/`, donc la pub se mesure par témoins (`"ads": "witness"`), pris dans « Encore une histoire » (`witness_rss`) :
  - leurs propres épisodes écartés ne conviennent pas : les chansons de Pierrot ont le même générique que les histoires, et l'annonce du Petit Nicolas n'a pas de pub ;
  - testé sur les 126 épisodes : pub coupée partout, dont 3 avec environ 2 s de trop ;
  - 37 épisodes gardaient d'autres annonces : remplacés le 2026-12-23, voir « Annonces hors du début ».
- **Numérotation étendue le 2026-10-18** : « S4E01 », « S02E03 », « PART 1 » et « 1ère partie ». Quand le numéro est en tête (« EP01 Mystère au camping - Dimanche »), la série est le texte qui suit, jusqu'au premier séparateur (`_series_after`). Sinon, tous les « EP01 … » d'une section, comme Bolduc, ne formaient qu'une série. L'ordre de tous les packs existants a été comparé avant et après la modification : il est identique.
- **Option `"order": "episode"`** (`episode_order`, `episode_number`). Chaque motif de numérotation donne une clé de série et un numéro. La clé, c'est le texte avant le numéro, la saison pour « S01 - EP08 », ou la liste entière pour « 10. … ». Chaque série est triée par numéro, puis placée à la position de son épisode le plus récent. Un tri global par numéro mélangerait les séries d'un même thème. `renumber_files` tourne à chaque synchronisation et renvoie le nombre de renommages, ajoutés au total « nouveau(x) ou modifié(s) » : un changement d'ordre régénère donc le pack. Activée le 2026-10-17 sur Les Bestioles, Mini vulgaire, Tina, la Grimm Académie, Belette et Ernest, Wild et Les Odyssées. La section Nouveautés reste triée par date (tag `TDRC`).
- **Doublons du flux** (deux titres identiques à la ponctuation près) : `dedupe_episodes` ne garde que le premier. Depuis que `renumber_files` tourne à chaque lancement, ce fichier unique recevait tour à tour les deux numéros d'ordre, et Wild était régénéré à chaque fois.
- **`--install` et les fichiers `._*` de la carte.** Sur la carte (FAT), macOS crée un `._<nom>` à côté de chaque fichier, soit environ 11 000 sur la carte, venus des copies Finder et Telmi Sync, et l'efface avec lui. `shutil.rmtree` sur un ancien pack plantait donc en `FileNotFoundError: '._ep0.png'`, et laissait l'ancien pack à moitié supprimé (bug du 2026-10-17, sur Caillou). `rmtree_sd` ignore les fichiers déjà disparus. L'installation peut être relancée telle quelle : le dossier temporaire `.telmi_tmp_<uuid>` est refait, et l'ancien dossier partiel, qui a encore son `metadata.json`, est reconnu puis supprimé.
- **Renommage comparé en NFC.** Le partage SMB renvoie les noms accentués en NFD : comparés tels quels au nom attendu (NFC), ils semblaient toujours différents. Trois fichiers de Belette et Ernest étaient « renommés » vers eux-mêmes à chaque lancement, et le pack régénéré pour rien.
- Un Ctrl-C pendant une conversion supprime le MP3 à moitié écrit (`except BaseException`). Sinon, il serait pris pour un épisode déjà téléchargé.
- `update.py` force l'affichage ligne par ligne (`sys.stdout.reconfigure(line_buffering=True)`), sinon `| tee update.log` n'affiche rien pendant de longues minutes. Lancement conseillé : `caffeinate -i python3 update.py 2>&1 | tee ~/telmi-update.log`.
- Fichiers locaux absents de la source ou exclus par le filtre : **conservés**, mais signalés (⚠). Rien n'est supprimé automatiquement.
- Un épisode supprimé à la main revient au prochain `update.py` s'il est toujours dans la source → l'écarter avec `exclude` (ex. `"bande-annonce"` pour le professeur Caillou).
- Couverture du show : téléchargée en `title.png` dans le dossier (utilisée par `generate_pack.py`)
- Conversion : M4A (ou autre) → MP3 128k 44100Hz via ffmpeg, tags ID3 (titre, date, pochette)
- Pagination : `page[number]` boucle indéfiniment → on pagine par `filter[startTime][lt]` + détection de doublons par ID

### Mapping stations

```python
STATIONS = {"1": "France Inter", "2": "France Info", "4": "France Musique",
            "5": "France Culture", "6": "FIP", "7": "Mouv'"}
```

## Fichiers du projet

```
telmi-podcasts/
├── update.py                 # Met à jour tous les packs de podcasts.json (point d'entrée habituel)
├── podcasts.json             # Ancien emplacement : la configuration vit sur le NAS (à supprimer après migration)
├── Dockerfile, docker-compose.yml, nightly.sh, requirements.txt  # mise à jour nocturne sur Harbour
├── web.py, web.css, cut.js   # Backoffice (service web du docker-compose)
├── generate_pack.py          # Génère un pack Telmi depuis un dossier MP3 (build_pack)
├── download_podcast.py       # Télécharge les épisodes (Radio France ou RSS), filtre par titre
├── intro.py                  # Coupe les pubs avant le générique (détection audio)
├── lengths.py                # Remplace les épisodes plus longs que la durée du flux (annonces)
├── intros/                   # Extraits de générique de référence (WAV)
├── piper_models/
│   ├── fr_FR-beatrice.onnx
│   ├── fr_FR-beatrice.onnx.json
│   ├── fr_FR-tom-medium.onnx      # Voix alternative (non utilisée)
│   └── fr_FR-tom-medium.onnx.json
└── CLAUDE.md                 # Ce fichier
```

## Références

- [Telmi](https://telmi.fr) — site officiel
- [Documentation format histoires](https://wiki.telmi.fr/developments/documentation_du_format_des_histoires/) — spec complète du format de pack
- [Telmi Sync GitHub](https://github.com/DantSu/Telmi-Sync) — source de l'application de synchronisation
- [Piper TTS](https://github.com/rhasspy/piper) — moteur TTS utilisé

## Points à valider / améliorations possibles

- Vérifier sur la console qu'une réinstallation (même UUID, version +1) **remplace** le pack

- Ajouter un paramètre `--age` pour personnaliser la valeur dans `metadata.json`
- Ajouter un paramètre `--description` pour la description du pack
- Permettre de choisir la voix TTS (Béatrice vs Dantsu) en argument
