# Data license

The speed camera data published in this repository's releases (`speedtraps.json.gz`) is derived from
OpenStreetMap and is made available under the
[Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/).

© OpenStreetMap contributors — https://www.openstreetmap.org/copyright

Country borders in `out/speedtrap_borders_v1.json` are derived from
[Natural Earth](https://www.naturalearthdata.com/) (public domain).

The package boundary geometry in `package-areas.geojson` is made with Natural Earth
1:10m Admin 0 and Admin 1. Natural Earth places these shapes in the
[public domain](https://www.naturalearthdata.com/about/terms-of-use/).
The file associates each outline with an ID in the offline map catalog described below.

The scripts in this repository are under the MIT License (`LICENSE`).

The offline map packages in the releases `maps-*` (`*.pmtiles`) and the list `offline-maps.json` are derived from
OpenStreetMap through the Protomaps basemap build and are likewise available under the ODbL 1.0,
© OpenStreetMap contributors. The offline map style in `offline_style/` follows the colours of openstreetmap-carto
(CC0); its glyphs are Noto Sans under the SIL Open Font License 1.1 (`offline_style/fonts/OFL.txt`).

The offline navigation packages in the releases `routing-*` (`*.valhalla.tar.gz`, Valhalla routing tiles) and the
list `offline-routing.json` are derived from OpenStreetMap through the extracts of
[Geofabrik](https://download.geofabrik.de/) and are likewise available under the ODbL 1.0,
© OpenStreetMap contributors. They are built with [Valhalla](https://github.com/valhalla/valhalla) (MIT).
