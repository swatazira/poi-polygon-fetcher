# POI building polygon fetcher

Given a list of POIs (points), return the best building outline for each by fusing two open building datasets:

- **VIDA** combined Google, Microsoft and OSM footprints (read remotely from FlatGeobuf files by country).
- **Overture Maps** buildings (read remotely from the public GeoParquet files on S3 with DuckDB).

It works for any country. It does not use hand-drawn polygons, cadastral parcels, category size priors or satellite imagery.

There are two ways to run it, both in this folder:

| File | What it is |
|---|---|
| `fetch_best_polygon.py` | Command-line tool and Python module |
| `polygon_app.py` | Streamlit web app: upload points, view polygons on a map, download results |
| `sample_10_pois.csv` | Sample input: 6 Australian POIs and 4 landmark demo points in the UK, US, India and Kenya |

## Setup

Python 3.9 or newer.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Command line

```
.venv/bin/python fetch_best_polygon.py --input sample_10_pois.csv --out result/ --all-candidates
```

| Option | Default | Meaning |
|---|---|---|
| `--input` | required | CSV or GeoJSON of points |
| `--out` | `polygon_result` | Output folder |
| `--country` | none | Default ISO alpha-3 for rows without a country |
| `--radius` | 75 | Search radius in metres |
| `--workers` | 4 | Parallel query groups |
| `--cell` | 0.05 | Grid size in degrees used to batch queries |
| `--release` | latest | Overture release, for example `2026-11-18.0` |
| `--all-candidates` | off | Also write every merged candidate polygon |
| `--no-vida`, `--no-overture` | off | Use a single source |

**Input columns** (names are matched case-insensitively):

- id: `poi_id`, `id`, `near_poi_id` or `store_id` (must be unique)
- latitude and longitude: `lat`/`lon`, `latitude`/`longitude` or `lng`
- optional: `name` (or `name_en`, `store_name`, `brand`), `country` (alpha-3 or alpha-2), `address`

If a POI has no country, it is detected from its coordinates. Country borders are downloaded once to `~/.cache/poly_fetch/`.

**Outputs** in the output folder:

- `best_polygons.geojson`: one polygon per POI
- `summary.csv`: status, confidence, sources, area, distance, number of candidates, Overture class and height, and any fetch errors
- `candidates.geojson`: every merged candidate (only with `--all-candidates`)

## Web app

```
.venv/bin/streamlit run polygon_app.py --server.address localhost
```

Open http://localhost:8501. Upload a file, type points into the table, or tick the sample box, then click **Fetch polygons**.
The map colours polygons by confidence, has a street/satellite layer switch (satellite is for viewing only) and an optional layer with all candidates.
You can download the polygons as GeoJSON, the table as CSV, or everything as a zip. Runs are saved in `app_runs/`.

The app warms up its Overture connection when the first page opens. This takes about 5 minutes, and the sidebar shows when it is ready. After that, a 10-POI run took about 95 seconds. A cold command-line run of the same file took about 9 minutes, because every worker pays the same startup cost.
The app accepts up to 5,000 points per run, and the map shows the first 2,000 polygons. For larger files use the command line.

## How the polygon is chosen

1. Fetch every VIDA and Overture building within the radius of the POI.
2. Merge near-identical shapes (IoU above 0.6) into one candidate and remember which sources agree.
3. Score each candidate:
   - contains the POI point: +3, otherwise minus 0.1 per metre of distance
   - VIDA and Overture both have it: +1
   - source quality, up to +0.5: OSM highest, Esri and unknown sources middle, Microsoft and Google ML models lowest
   - slight preference for the smaller building: minus 0.1 times ln(area)
4. Return the highest-scoring candidate unchanged. Nothing is cropped or resized.

The weights are defaults and have not been tuned against labelled data.

**Status:** `CONTAINS_POINT`, `NEARBY_ONLY` (a building within the radius but not containing the point), `NO_CANDIDATES`, or `ERROR`.

**Confidence:** `high` = contains the point and both providers agree. `medium` = contains the point, one provider. `low` = nearest building only. `none` = no building.

## Limits

- The result is a whole building outline. A polygon drawn by hand for a shop or site is usually smaller, or larger for lot-type sites such as fuel stations.
- For POIs inside large complexes or with inaccurate coordinates, the result may be a small nearby structure. These are marked `low`.
- VIDA availability varies by country. If its file is missing, the run continues with Overture alone and records the error in `summary.csv`.
- Building coverage and quality depend on the sources. OSM outlines are usually cleaner than ML-derived shapes.
- The web app is a single-user local tool. Hosting it for a team needs a deployment.

## Data and licences

Check the licences before redistributing results. Overture buildings carry per-source licences (for example ODbL for OSM-derived data), and VIDA's combined dataset is published on Source Cooperative. Keep the OpenStreetMap attribution where OSM data is used.
