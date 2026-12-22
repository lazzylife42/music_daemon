# music_daemon

music_daemon est un outil en ligne de commande pour DJ, sur Mac. Il s'occupe des tâches
répétitives autour d'une bibliothèque musicale : récupérer les morceaux de tes playlists YouTube,
les préparer pour Rekordbox, repérer les doublons et les fichiers de mauvaise qualité, et
retrouver en vinyle les morceaux que tu joues le plus.

Tout se passe sur ton Mac. L'outil garde ce qu'il sait dans un seul fichier, `dj_sync.db`, posé
à la racine de ta bibliothèque. Il n'efface jamais un fichier audio : au pire, il le déplace dans
un dossier à part, et tu peux annuler.

```mermaid
flowchart LR
  YT[Playlists YouTube] -- "sync yt" --> LIB[(Bibliothèque)]
  LIB -- "scan / analyze" --> DB[(dj_sync.db)]
  RB[XML Rekordbox] -- import-rekordbox --> DB
  DB -- "sync rekordbox" --> RBX[rekordbox_yt.xml]
  DB <-- "discogs match" --> DG[API Discogs]
  DB -- "discogs want / owned" --> DG
  DB --> WEB["mdm web (127.0.0.1)"]
```

## Ce que ça fait

**Synchroniser YouTube.** Tu donnes les liens de tes playlists YouTube. `mdm sync yt` télécharge
les morceaux qui manquent dans ta bibliothèque, en gardant l'audio d'origine quand YouTube le
permet, et écrit une playlist `.m3u8` par playlist YouTube. Un morceau déjà téléchargé ne l'est
pas une seconde fois, et la page `mdm web` t'aide à relier les autres à tes propres fichiers.

**Préparer Rekordbox.** `mdm sync rekordbox` écrit un fichier `rekordbox_yt.xml` que Rekordbox
sait lire. Tu y retrouves tes playlists YouTube, prêtes à importer, sans toucher à ta collection
existante.

**Ranger la bibliothèque.** `mdm scan` repère les doublons, en comparant les noms, les tags et,
si tu as lancé `mdm analyze`, l'empreinte audio. Il garde la meilleure copie et, si tu le
demandes, range les autres dans `_duplicates`. `mdm analyze` mesure aussi la vraie qualité de
chaque fichier : un « 320 kb/s » dont le son s'arrête à 16 kHz est en réalité un 128 kb/s.

**Trouver les vinyles.** À partir des morceaux que tu joues dans Rekordbox, `mdm discogs` cherche
sur Discogs les disques qui les contiennent, choisit les pressages les moins chers, préfère un
album qui regroupe plusieurs de tes morceaux, les ajoute à ta wantlist et suit ce que tu achètes.

**Tourner tout seul.** `mdm daemon install` programme la synchronisation YouTube et l'export
Rekordbox une fois par jour.

**Tout voir dans une page.** `mdm web` ouvre une page locale : l'état de ta collection, le tri
des cas que l'outil n'a pas su trancher, et les réglages.

## Ce qu'il te faut

Un Mac avec [Homebrew](https://brew.sh) et Python 3.11 ou plus récent. Rekordbox 6 ou 7 pour
l'import des playlists, et un compte Discogs gratuit pour la partie vinyles. Le démon quotidien
et la fenêtre de choix de fichiers ne marchent que sur Mac.

## Installation

```sh
brew install python@3.11 ffmpeg chromaprint
git clone https://github.com/lazzylife42/music_daemon.git
cd music_daemon
python3.11 -m venv .venv
.venv/bin/pip install -e '.[analyze]'
```

`ffmpeg` sert à lire l'audio et `chromaprint` à calculer les empreintes. La commande s'appelle
`.venv/bin/music_daemon`. Pour taper simplement `mdm`, ajoute cette ligne à ton `~/.zshrc` en
adaptant le chemin, puis lance `source ~/.zshrc` :

```sh
alias mdm="$HOME/chemin/vers/music_daemon/.venv/bin/music_daemon"
```

## Configuration

La configuration vit dans `~/.config/music_daemon/config.yaml`. Pars de l'exemple fourni, qui
est commenté :

```sh
mkdir -p ~/.config/music_daemon
cp .config/config.example.yaml ~/.config/music_daemon/config.yaml
```

Le seul champ obligatoire est le chemin de ta bibliothèque. Ajoute ensuite les liens de tes
playlists YouTube et, si tu utilises Rekordbox, le chemin de son export XML (dans Rekordbox :
Fichier > Exporter la collection au format xml).

Renseigne ce chemin Rekordbox avant de ranger des doublons : c'est grâce à lui que l'outil sait
quels fichiers Rekordbox utilise, pour ne jamais les déplacer.

Si la configuration manque, l'outil en écrit une vide et s'arrête, plutôt que de tourner sur un
dossier deviné. Une valeur invalide l'arrête aussi, avec un message qui dit quoi corriger. Tu
peux aussi tout régler depuis l'onglet RÉGLAGES de `mdm web`.

## Premiers pas

```sh
mdm scan                 # ce que contient la bibliothèque, et les doublons (ne déplace rien)
mdm sync yt --dry-run    # ce qui serait téléchargé
mdm sync yt              # télécharge
mdm sync rekordbox       # écrit le fichier pour Rekordbox
mdm web                  # ouvre la page locale
```

Toutes les commandes qui écrivent ou déplacent quelque chose acceptent `--dry-run`, qui montre ce
qui se passerait sans rien faire. C'est une bonne habitude la première fois.

## Importer dans Rekordbox

Rekordbox ne lit pas `rekordbox_yt.xml` tout seul. Attention à ne pas passer par Fichier >
Bibliothèque > Importer la bibliothèque : ce menu remplace toute ta collection.

À faire une seule fois :

1. Préférences > Avancé > Base de données > rekordbox xml > Bibliothèque importée : choisis le
   fichier `_playlists/rekordbox_yt.xml` de ta bibliothèque.
2. Préférences > Affichage > Mise en page : coche rekordbox xml.

Ensuite, à chaque mise à jour, recharge rekordbox xml dans la colonne de gauche, ouvre Listes de
lecture > music_daemon, puis fais un clic droit sur une playlist et choisis Importer la liste de
lecture. Les morceaux que tu avais déjà gardent leurs cues, leurs grilles et leurs compteurs de
lecture.

## Le démon quotidien

```sh
mdm daemon install       # tous les jours à 10 h ; --hour pour choisir l'heure
```

Chaque jour, le Mac lance `sync yt` puis `sync rekordbox`. S'il dormait à l'heure prévue, il le
fait au réveil. Ce qui s'est passé est écrit dans `_logs/launchd.log`. L'import dans Rekordbox
reste à faire à la main. `mdm daemon uninstall` retire la tâche. Si tu déplaces le dossier du
projet, relance `mdm daemon install`.

Si des téléchargements échouent avec une erreur HTTP 403, c'est presque toujours que yt-dlp, la
bibliothèque qui télécharge depuis YouTube, est trop ancienne : `.venv/bin/pip install -U yt-dlp`.

## Les vinyles avec Discogs

Il te faut d'abord un jeton personnel Discogs (discogs.com > Settings > Developers > Generate new
token). Il ne va jamais dans un fichier : colle-le dans l'onglet RÉGLAGES de `mdm web`, qui le
vérifie auprès de Discogs puis le range dans le trousseau macOS. Tu peux aussi le saisir dans le
Terminal, sans qu'il apparaisse dans l'historique :

```sh
security add-generic-password -U -a "$USER" -s discogs-token -w
```

Indique ensuite dans la configuration les playlists Rekordbox à chercher (`discogs.playlists`),
puis suis ces étapes :

1. `mdm import-rekordbox` lit tes morceaux et leurs compteurs de lecture depuis l'export XML.
2. `mdm discogs match` cherche chaque morceau sur Discogs et relève les pressages vinyle les
   moins chers. Ce que tu possèdes déjà sur Discogs est ignoré. Comptent environ une seconde par
   requête ; tu peux l'interrompre et le relancer, il reprend où il en était.
3. `mdm discogs web` te montre les morceaux trouvés sur plusieurs disques, ou nulle part, pour
   que tu choisisses (touches 1 à 9, ou un lien Discogs collé).
4. `mdm discogs match`, une seconde fois, donne un prix aux disques que tu as choisis.
5. `mdm discogs want` ajoute ces pressages à ta wantlist Discogs. Lance-le d'abord avec
   `--dry-run`.
6. Tu achètes sur discogs.com, puis tu ajoutes tes achats à ta collection Discogs.
7. `mdm discogs owned` marque ces morceaux comme possédés et retire de ta wantlist leurs autres
   pressages. Il ne retire que ce que l'outil y avait lui-même ajouté.

Les prix sont ceux de l'offre la moins chère, tous états confondus, sans les frais de port.

## Explorer sa discographie

`mdm discogs info` enregistre, pour chaque disque trouvé, son label, son année, son pays, ses
styles et le nombre de personnes qui l'ont ou le cherchent sur Discogs. Le notebook
`notebooks/dataviz.ipynb` propose des exercices pour explorer ces données toi-même : diversité
des styles, morceaux les plus joués, disques rares, styles par décennie, liens entre labels et
artistes. Les solutions ne sont pas fournies, et la base y est ouverte en lecture seule.

```sh
.venv/bin/pip install -e '.[viz]'
mdm discogs info
.venv/bin/jupyter lab notebooks/dataviz.ipynb
```

## Toutes les commandes

| Commande | Rôle |
|---|---|
| `mdm scan` | État de la bibliothèque et doublons ; `--prune-duplicates` range les moins bonnes copies |
| `mdm undo-prune` | Annule le dernier rangement |
| `mdm analyze` | Mesure la qualité réelle et l'empreinte audio de chaque fichier |
| `mdm sync yt` | Télécharge ce qui manque ; `--retry-failed` retente les échecs |
| `mdm sync rekordbox` | Écrit le fichier à importer dans Rekordbox |
| `mdm import-rekordbox` | Lit ta collection Rekordbox |
| `mdm stats`, `mdm todo` | Ce que sait l'outil, et ce qu'il reste à faire à la main |
| `mdm web` | Ouvre la page locale |
| `mdm discogs match`, `web`, `want`, `owned`, `info` | La partie vinyles |
| `mdm daemon install`, `uninstall` | Le passage quotidien |

`mdm <commande> --help` détaille les options de chaque commande.

## Sécurité et vie privée

Le jeton Discogs reste dans le trousseau macOS, jamais dans un fichier. YouTube est toujours
appelé sans compte ni cookies. La page web n'est accessible que depuis ton Mac et refuse les
requêtes venant d'autres sites. Aucun fichier audio n'est supprimé : les doublons sont déplacés,
et chaque déplacement est noté pour pouvoir être annulé.

## Usage responsable

Le téléchargement depuis YouTube passe par [yt-dlp](https://github.com/yt-dlp/yt-dlp). Il est
encadré par les conditions d'utilisation de YouTube, et les morceaux appartiennent à leurs
ayants droit. C'est à toi de vérifier ce que tu as le droit de télécharger et de jouer. Pour
jouer en public, achète tes morceaux : c'est aussi à ça que sert la partie Discogs.

## Fait avec l'IA

Ce projet a été écrit avec l'aide de [Claude Code](https://claude.com/claude-code), l'assistant
de programmation d'Anthropic. Une grande partie du code, des tests et de cette documentation a
été générée par l'IA, sous la direction de l'auteur, qui a défini les besoins, fait les choix et
validé chaque étape, puis utilisé l'outil sur sa propre bibliothèque. Les commits concernés
portent la mention `Co-Authored-By: Claude`. Les tests automatiques couvrent la logique, mais
lance une commande avec `--dry-run` avant de l'utiliser sur ta bibliothèque.

## Développement

```sh
.venv/bin/pip install -e '.[analyze,dev]'
.venv/bin/python -m pytest -q
```

## Licence

Distribué sous licence [GPL-3.0](LICENSE). Tu peux utiliser, modifier et partager ce code. Une
version modifiée que tu partages doit rester sous la même licence.
