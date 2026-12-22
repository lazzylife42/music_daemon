# TODO

## Roadmap
- [x] Step 1: Rekordbox XML import (songs)
- [x] Step 2: dj_sync ported into modules, audio fingerprint duplicates
- [ ] Step 3: Discogs (match, review, wantlist, collection sync): first real run on 🏠 House Music
  - [x] `discogs budget 150`: best basket for a budget (most played songs per franc, an album
        counts once), prices in CHF (`curr_abbr=CHF`), shipping as a flat estimate per record
        (unknown to the API), `--refresh` to reprice only the basket
- [ ] Step 4: Cloudflare dashboard (read-only first, command queue polled by the Mac),
      lifecycle yt -> wanted -> owned_vinyl -> ripped -> upgraded

## Side quests
- [ ] Visualiser et mesurer ma discographie (je la code moi-même, ML + dataviz)
  - Prérequis : `discogs match` lancé sur une bonne partie de la bibliothèque, et stocker
    les métadonnées des releases (label, année, pays, styles, have/want) : pas encore en base.
  - Vues :
    1. Graphe label ↔ artiste pondéré par mes play counts (networkx, puis Gephi ou d3/Cosmograph)
    2. Heatmap année de sortie × style
    3. Courbe de rareté : morceaux très joués mais peu possédés sur Discogs (have bas)
    4. Sankey playlists 2K22 → 2K26 (évolution du goût)
    5. Funnel du cycle de vie yt → wanted → owned_vinyl → ripped → upgraded
  - Métriques : entropie de Shannon des styles/labels, « digger score » (plays × 1/have),
    concentration des plays (part du top 10 %), qualité moyenne par source (cutoff, bitrate).
  - Stack : SQLite (une vue SQL par métrique), export JSON vers une page statique,
    branchement plus tard sur le dashboard Cloudflare de l'étape 4.
