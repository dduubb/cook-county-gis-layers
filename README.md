# Cook County GIS layers

Build static boundary overlays from [Cook County GIS](https://gis.cookcountyil.gov/traditional/rest/services/politicalBoundary/MapServer). Each layer has an independent PMTiles archive for MapLibre, GeoParquet for analysis and GeoJSON for interchange. Refresh the boundaries without rebuilding the [basemap](https://github.com/dduubb/cook-county-basemap). No tile server or scheduled worker is required.

## Run on demand

Open [Build Cook County GIS layers](https://github.com/dduubb/cook-county-gis-layers/actions/workflows/build.yml), choose **Run workflow** on main and keep **build**, **all**, **all** for a complete package. Download the **gis-layers** artifact from the run summary. GitHub retains it for 14 days. Archive snapshots you want to keep. Editing the workflow, builder, preview or layer configuration on main also triggers a full build.

| Selection | Category | Service layer | Label | Zoom |
| --- | --- | --- | --- | --- |
| political_township | administrative | 3 | NAME | 7–13 |
| municipality | administrative | 2 | MUNICIPALITY | 7–15 |
| tif_district | taxation | 24 | AGENCY_DESCRIPTION | 8–14 |
| chicago_neighborhoods | neighborhoods | Chicago Data Portal | pri_neigh | 8–15 |

To refresh a subset, enter a category or selection above. Available formats are all, pmtiles, geojson and geoparquet. A partial catalog covers only its own files. Never replace the full deployment with a partial build.

- **inventory** lists the service layers and configured IDs in inventory.json without downloading polygons.
- **validate** checks an earlier build's files, checksums and feature IDs. Enter the numeric run ID from the end of that run's GitHub URL. The artifact must still be available.
- **compare** validates an earlier build and downloads a fresh snapshot. It writes changes.json with added, removed and changed GlobalIDs for the selected layers. Any difference in the selected source attributes or geometry counts as a change, including a renumbered OBJECTID. Missing baselines are flagged separately.

Chicago neighborhoods are downloaded as GeoJSON from the [City of Chicago's tabular neighborhood dataset](https://data.cityofchicago.org/Facilities-Geographic-Boundaries/Neighborhoods_2012b/y6yq-dbs2), corresponding to its [neighborhood boundaries](https://data.cityofchicago.org/Facilities-Geographic-Boundaries/Boundaries-Neighborhoods/bbvz-uum9). Their IDs are generated from the source neighborhood name for repeatable comparisons. The City describes these boundaries as approximate and the names as unofficial; don't treat them as authoritative neighborhood definitions. Select `chicago_neighborhoods` or `neighborhoods` to build this layer on its own.

## Serve the files

Extract the full artifact to a staging directory. Confirm that catalog.json has partial set to false. Keep the prior folder for rollback and replace the whole gis-layers directory together. The workflow has no access to your server.

| Web path | Content |
| --- | --- |
| data/geography/basemap/ | Extracted basemap package with styles, fonts, sprites and preview/vendor |
| data/geography/gis-layers/catalog.json | Layer paths, output filenames, source details, build time and quality counts |
| data/geography/gis-layers/preview/index.html | Toggle boundaries and click a polygon for its label and ID |
| data/geography/gis-layers/administrative/political_township/data.pmtiles | Example vector source |

Serve both directories from the same origin over HTTP or HTTPS. Confirm a byte-range request to a PMTiles file returns HTTP 206 and the requested bytes. Avoid whole-file compression on PMTiles. Refresh caches when replacing files. The preview loads MapLibre and the PMTiles protocol from the sibling basemap package. Each layer's style.json is a fragment. The preview resolves its archive URL against the layer directory and inserts the overlay below the basemap labels.

## Read the quality reports

The source is a current GIS snapshot. Retrieval time does not establish an effective tax year. Use authoritative records for parcel or taxing district assignments. Feature counts can include multiple polygons for one jurisdiction and polygons with missing names.

Each folder retains source.geojson with selected fields and original returned geometry in WGS84, service metadata, manifest.json and exceptions.json. Missing labels stay blank. Invalid geometry is repaired in the derived files only. The build fails if a repair changes area in the returned coordinate system by more than 0.01%. This check is for quality control only.

The builder compares the service OBJECTID sets before and after extraction and reads the outputs back. Every source ID must appear at maximum tile zoom. Small polygons can disappear at lower zooms. See unique_ids_per_zoom in the catalog. Use the analytical files for complete geometry. SHA256SUMS covers the package contents.

## Develop

Use Debian 13 with gdal-bin, python3-gdal, python3-venv and curl, as in the workflow. Run from the repository root with a fresh output path.

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install pyarrow==22.0.0
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python layers.py --output out/gis-layers
.venv/bin/python layers.py --operation validate --previous out/gis-layers
```

To add a polygon layer, review the inventory and the service's field definitions. Add an entry in config/layers.json with a unique ID, category, layer number, approved public fields, label, color and zoom bounds. The current extractor expects OBJECTID and GlobalID. Test the layer individually and review the exception and zoom reports before including it in a deployment.
