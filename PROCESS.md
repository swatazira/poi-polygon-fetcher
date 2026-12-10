# How we got here: POI polygon project, start to finish

This is the history and findings behind the tools in this folder (`fetch_best_polygon.py`, `polygon_app.py`).
For how to run the tools, see `README.md`. The scripts used in the study stages (stages 1 to 8) were moved to
`_archive_test_building_ai/` next to the repo and are not committed. Numbers below come from the runs described.

## Goal

Turn a POI point into a polygon close to the one a person would draw by hand, using open data.
The first study was Australia (6,067 POIs). The end product is a generic tool that works for any country.

## Data

| Data | Size | Notes |
|---|---|---|
| `AUS.csv` | 6,067 POIs | brand, cat1, cat2, address, lat/lon, `near_poi_id` (unique) |
| `Polygons_AUS.geojson` | 1,293 hand-drawn polygons | all join to `AUS.csv` by lat/lon and name. Median area about 276 m2, median 5 vertices, every polygon contains its point. For 398 the drawer moved the point (`new_lat`/`new_lon`) |
| Melbourne subset | 87 points, 8 hand-drawn polygons | clipped for a proof of concept |
| City of Melbourne parcels | 15,368 | the only cadastral data used; median parcel 223 m2 |

## Stages

### 1. Study the data
Looked at the hand-drawn polygons against `AUS.csv`. Hand-drawn shapes are small and simple. Fuel stations are large (median about 1,800 m2) and banks and fast food are small (about 140 to 390 m2).

### 2. VIDA on Melbourne (87 POIs)
Adapted `test_vida.py` to read GeoJSON points and fetch VIDA buildings within 75 m from remote FlatGeobuf files (no country download).
72 POIs had a building containing the point, 15 had buildings nearby only. VIDA candidates numbered 779 polygons.

### 3. Cadastral parcels on Melbourne
78 points fall in exactly one parcel, 8 in two, 1 in none. Only 44 POI addresses matched the parcel address on street number and name.
Parcels are legal lots, not buildings.

### 4. First polygon agent (Melbourne, rule-based)
Target area from hand-drawn medians (brand, then cat2, then cat1). Pick the VIDA building or parcel closest to that area, then crop or grow it.
Scored against the 8 hand-drawn polygons: mean IoU **0.28**, against 0.25 for parcels alone and 0.08 for buildings alone. Eight samples is too few to tune on.

### 5. VIDA for all 6,067 AUS POIs
Split by state into 26 chunks, 8 parallel workers, 14 minutes, no errors.
5,026 POIs (83%) had a building containing the point, 1,031 had buildings nearby only, 10 had none within 75 m. 69,304 candidate polygons; the 5,040 that contain a point came from Microsoft (4,840) and OSM (200). No Google polygons appear in Australia.
The containing building has a median of 753 m2, about three times the hand-drawn median.

### 6. Overture for all POIs
Overture buildings (release 2026-11-18.0) queried with DuckDB over the public S3 files, one query per 0.05 degree grid cell (1,403 cells).
The first query in every worker takes about 4 to 5 minutes. A network drop failed 65 cells, and re-running the resumable script completed them.
Overture is mostly OSM in Australia (about 87% of matched polygons), and its footprints are tighter (median containing 528 m2 against VIDA's 755 m2).
On the 6,002 POIs covered in the first pass, the two sources agreed on a containing building for 4,582 POIs, with a median IoU of 0.67.

### 7. Compare against hand-drawn polygons (1,289 POIs)

| Method | Mean IoU | Share above 0.5 |
|---|---|---|
| VIDA, smallest containing building | 0.15 | 6% |
| Overture, smallest containing building | 0.18 | 11% |
| Best candidate from either source (ceiling) | 0.26 | 16% |

Whole buildings are the wrong shape: the drawer outlines the shop or site, not the building.

### 8. Fusion with address matching and size crop
Fetched Overture address points (G-NAF in Australia) and wrote a fusion script: merge both sources, score candidates, pick one, crop to the category area.
- Cropping helped most: mean IoU **0.26**, which beats the best whole building available (0.25).
- Address matching did **not** help. The address point lies inside the hand-drawn polygon 57% of the time, the POI point 83%. Where the two differ by more than 15 m, choosing by address gave IoU 0.11 against 0.19 by POI point. It was kept as a small tie-breaker only.
- The only thing learned from the hand-drawn polygons was the category median area. The scoring weights were set by hand. 58% of polygons were cropped, the rest kept whole.
- The address weight was set after seeing the evaluation, so the score is slightly optimistic.

### 9. Generic fetcher and web app
Per the decision to stop using hand-drawn polygons and make the tool work for any country, `fetch_best_polygon.py` fetches both sources, merges and scores candidates, and returns the best whole building. It detects the country from coordinates, falls back to Overture alone if VIDA has no file for a country, and labels each result `high`, `medium`, `low` or `none` confidence.
Sample run of 10 POIs (6 Australian, 4 landmark demo points in the UK, US, India and Kenya): 9 contain the point, 1 nearby only, countries detected correctly, and Google-sourced buildings appeared for Kenya.
`polygon_app.py` wraps it in a Streamlit app with a map, confidence colours and downloads.

Speed: the first Overture query takes about 5 minutes (291 s measured). A cold 10-POI run took 538 s. After warm-up, in the app's single process, it took 95 s. The app warms up when the first page opens.

## Findings

1. Hand-drawn polygons are shop or site outlines, 2 to 3 times smaller than the buildings around them. No open building source reproduces them.
2. Overture is a better base than VIDA in Australia: more containing buildings, tighter shapes, higher IoU. Combining both is better still.
3. A category-typical size, learned from hand-drawn polygons, was the only learned signal that helped. Cropping gave the largest gain.
4. Address matching is not a good way to choose a building here. G-NAF points sit at property or frontage positions.
5. IoU stayed low (0.26 at best). Size is handled; the position and shape the drawer chooses are not.

## Decisions along the way

- No satellite imagery in the selection logic. The app offers satellite as a view-only layer.
- Hand-drawn polygons were dropped from the generic tool, so it returns whole buildings and does not crop.
- Files from the study were archived, not deleted, because the source data and 40+ minutes of fetch results are costly to recreate.

## Open items

- Learn the position, orientation and shape of hand-drawn polygons relative to the point and nearby buildings. This is the main route past 0.26 IoU.
- Without hand-drawn data in a country: transfer size priors from Australia, derive them from building sizes, use a manual table, or collect 30 to 50 samples. None is tested outside Australia.
- Lot-type sites (fuel stations, car dealers, big retail) may need OSM land-use polygons, since parcels are not available globally.
- Cadastral data exists per country with different formats. It is not part of the generic tool.
- Hosting the app for a team needs a deployment. It is a single-user local tool today.

## Operational notes

- All batch scripts were resumable. After a network failure, re-running the same command skipped finished chunks.
- Each Overture worker pays the multi-minute startup. A long-lived process, like the app, pays it once.
- "Matched polygons" in the study means a building polygon that contains the POI point. It does not mean the polygon is the correct one.
- Credentials were kept out of the repo. `connections.yaml` and similar files sit in the workspace root, outside this folder.
