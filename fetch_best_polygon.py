#!/usr/bin/env python3
"""Fetch the best building polygon for each POI by fusing VIDA and Overture Maps.

Works for any country. No hand-drawn polygons, parcels or category priors are used.

  .venv/bin/python fetch_best_polygon.py --input pois.csv --out result/ [--country AUS] [--workers 4]

Input: CSV (or GeoJSON of Points) with an id, latitude and longitude. Recognised columns:
  id:       poi_id | id | near_poi_id | store_id
  lat/lon:  lat, lon | latitude, longitude | lng
  name:     name | name_en | store_name | brand       (optional)
  country:  country | country_iso | iso3 | iso_a3     (optional, ISO alpha-3 or alpha-2)
  address:  address                                      (optional, carried through)
If a POI has no country it is detected from its coordinates (country borders are downloaded
once to ~/.cache/poly_fetch/). Use --country to set a default for the whole file.

How the polygon is chosen, per POI:
  1. Fetch VIDA (Google + Microsoft + OSM) and Overture buildings within --radius metres.
  2. Merge near-identical shapes (IoU > 0.6) into one candidate and remember which sources agree.
  3. Score: contains the POI point (+3, else minus 0.1 per metre away), VIDA and Overture both
     have it (+1), source quality (OSM > Esri/other > ML models; up to +0.5), and a small
     preference for the smaller of two otherwise equal buildings (-0.1 * ln(area)).
  4. Return the highest score. Nothing is cropped or resized: the output is a real building outline.

Outputs in --out: best_polygons.geojson, summary.csv, and candidates.geojson with --all-candidates.
Requires: fiona, pyproj, shapely, duckdb.
"""
import argparse
import csv
import json
import math
import re
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

CACHE = Path.home() / '.cache' / 'poly_fetch'
COUNTRIES_URL = 'https://raw.githubusercontent.com/datasets/geo-countries/main/data/countries.geojson'
VIDA_BASE = 'https://data.source.coop/vida/google-microsoft-osm-open-buildings/flatgeobuf/by_country'
STAC = 'https://stac.overturemaps.org/catalog.json'
FALLBACK_RELEASE = '2026-11-18.0'
MIN_AREA_M2 = 10.0
MERGE_IOU = 0.6
# Source quality: OSM and national datasets are hand-mapped outlines, ML models are approximations.
QUALITY = {'openstreetmap': 3, 'osm': 3, 'esri community maps': 2,
           'microsoft ml buildings': 1, 'microsoft': 1, 'google open buildings': 1, 'google': 1}
DEFAULT_QUALITY = 2
W = {'contain': 3.0, 'dist': 0.10, 'agree': 1.0, 'quality': 0.5, 'size': 0.10}

_state = {}


# ----------------------------------------------------------------------------- inputs
def pick(header, names):
    low = {h.lower().strip(): h for h in header}
    for n in names:
        if n in low:
            return low[n]
    return None


def read_pois(path):
    path = Path(path)
    rows = []
    if path.suffix.lower() in ('.geojson', '.json'):
        for i, f in enumerate(json.load(open(path))['features']):
            g = f.get('geometry') or {}
            if g.get('type') != 'Point':
                continue
            p = f.get('properties') or {}
            rows.append({'poi_id': str(p.get('poi_id') or p.get('id') or p.get('near_poi_id') or 'pt{}'.format(i)),
                         'name': p.get('name') or p.get('name_en') or '', 'lat': g['coordinates'][1], 'lon': g['coordinates'][0],
                         'country': p.get('country') or '', 'address': p.get('address') or ''})
        return rows
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        h = reader.fieldnames or []
        c = {k: pick(h, v) for k, v in {
            'id': ['poi_id', 'id', 'near_poi_id', 'store_id'], 'lat': ['lat', 'latitude'], 'lon': ['lon', 'lng', 'longitude'],
            'name': ['name', 'name_en', 'store_name', 'brand'], 'country': ['country', 'country_iso', 'iso3', 'iso_a3'],
            'address': ['address']}.items()}
        if not (c['id'] and c['lat'] and c['lon']):
            sys.exit('Input needs id, latitude and longitude columns. Found: {}'.format(', '.join(h)))
        for r in reader:
            try:
                lat, lon = float(r[c['lat']]), float(r[c['lon']])
            except (TypeError, ValueError):
                continue
            rows.append({'poi_id': str(r[c['id']]).strip(), 'name': r.get(c['name'], '') if c['name'] else '',
                         'lat': lat, 'lon': lon, 'country': (r.get(c['country'], '') if c['country'] else '').strip().upper(),
                         'address': r.get(c['address'], '') if c['address'] else ''})
    return rows


def load_countries():
    from shapely.geometry import shape
    from shapely.strtree import STRtree
    CACHE.mkdir(parents=True, exist_ok=True)
    p = CACHE / 'countries.geojson'
    if not p.exists():
        print('Downloading country borders once to', p, flush=True)
        urllib.request.urlretrieve(COUNTRIES_URL, p)
    feats = json.load(open(p))['features']
    geoms = [shape(f['geometry']) for f in feats]
    a3 = [f['properties']['ISO3166-1-Alpha-3'] for f in feats]
    a2 = {f['properties']['ISO3166-1-Alpha-2']: f['properties']['ISO3166-1-Alpha-3'] for f in feats}
    return STRtree(geoms), geoms, a3, a2


def resolve_countries(pois, default):
    need = [p for p in pois if not (p['country'] or default)]
    short = [p for p in pois if len(p['country']) == 2]
    if need or short:
        from shapely.geometry import Point
        tree, geoms, a3, a2 = load_countries()
        for p in short:
            p['country'] = a2.get(p['country'], p['country'])
        for p in need:
            pt = Point(p['lon'], p['lat'])
            hit = [i for i in tree.query(pt) if geoms[i].covers(pt)]
            if not hit:  # coastal points: nearest country within about 20 km
                i = int(tree.nearest(pt))
                hit = [i] if geoms[i].distance(pt) < 0.2 else []
            p['country'] = a3[hit[0]] if hit else ''
    for p in pois:
        p['country'] = p['country'] or default or ''
    return pois


def latest_release():
    try:
        return json.load(urllib.request.urlopen(STAC, timeout=20)).get('latest') or FALLBACK_RELEASE
    except Exception:
        return FALLBACK_RELEASE


# ----------------------------------------------------------------------------- fetching
def retry(fn, tries=4):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise last


def fetch_vida(country, bounds):
    import fiona
    from pyproj import CRS
    if not re.fullmatch(r'[A-Z]{3}', country or ''):
        raise ValueError('no valid ISO alpha-3 country for VIDA')
    url = '{0}/country_iso={1}/{1}.fgb'.format(VIDA_BASE, country)

    def go():
        with fiona.Env(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR', GDAL_HTTP_CONNECTTIMEOUT='15', GDAL_HTTP_TIMEOUT='90',
                       GDAL_HTTP_MAX_RETRY='2', GDAL_HTTP_RETRY_DELAY='2'):
            with fiona.open('/vsicurl/' + url) as src:
                crs = src.crs_wkt or src.crs
                if crs and CRS.from_user_input(crs) != CRS.from_epsg(4326):
                    raise RuntimeError('unexpected VIDA CRS {}'.format(crs))
                return [{'geometry': dict(f['geometry']), 'source': 'vida', 'dataset': str(f['properties'].get('bf_source') or ''),
                         'props': {}} for f in src.filter(bbox=bounds) if f['geometry']]
    return retry(go)


def overture_connection():
    if 'duck' not in _state:
        import duckdb
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2';")
        _state['duck'] = con
    # A cursor shares the warm connection's cached file metadata and is safe to use from a thread.
    return _state['duck'].cursor()


def warm_up(release):
    """Run one tiny query so later queries in this process skip the multi-minute metadata load."""
    src = "read_parquet('s3://overturemaps-us-west-2/release/{}/theme=buildings/type=building/*',hive_partitioning=1)".format(release)
    sql = "select count(*) from {} where bbox.xmin < 0.001 and bbox.xmax > 0 and bbox.ymin < 0.001 and bbox.ymax > 0".format(src)
    retry(lambda: overture_connection().execute(sql).fetchall())


def fetch_overture(release, bounds):
    from shapely import wkt
    from shapely.geometry import mapping
    x0, y0, x1, y1 = bounds
    src = "read_parquet('s3://overturemaps-us-west-2/release/{}/theme=buildings/type=building/*',hive_partitioning=1)".format(release)
    sql = """select class, subtype, height, num_floors, sources[1].dataset, ST_AsText(geometry)
             from {} where bbox.xmin < {} and bbox.xmax > {} and bbox.ymin < {} and bbox.ymax > {}""".format(src, x1, x0, y1, y0)
    res = retry(lambda: overture_connection().execute(sql).fetchall())
    return [{'geometry': mapping(wkt.loads(g)), 'source': 'overture', 'dataset': ds or '',
             'props': {'class': c, 'subtype': s, 'height': h, 'num_floors': n}} for c, s, h, n, ds, g in res]


# ----------------------------------------------------------------------------- selection
def quality(dataset):
    return QUALITY.get((dataset or '').lower(), DEFAULT_QUALITY)


def iou(a, b):
    u = a.union(b).area
    return a.intersection(b).area / u if u else 0.0


def choose(poi, feats, radius):
    """Return (best_cluster, info, all_clusters) for one POI."""
    import pyproj
    from shapely.geometry import Point, shape
    from shapely.ops import transform
    lat, lon = poi['lat'], poi['lon']
    proj = pyproj.Transformer.from_crs('EPSG:4326', pyproj.CRS.from_proj4(
        '+proj=aeqd +lat_0={} +lon_0={} +datum=WGS84 +units=m +no_defs'.format(lat, lon)), always_xy=True).transform
    dlat = radius / 110000.0
    dlon = radius / (110000.0 * max(math.cos(math.radians(lat)), 0.01))
    pt = Point(0, 0)
    items = []
    for f in feats:
        try:
            g = shape(f['geometry'])
            b = g.bounds
            if b[2] < lon - dlon or b[0] > lon + dlon or b[3] < lat - dlat or b[1] > lat + dlat:
                continue
            if g.geom_type not in ('Polygon', 'MultiPolygon'):
                continue
            if not g.is_valid:
                g = g.buffer(0)
            m = transform(proj, g)
            if m.is_empty or m.area < MIN_AREA_M2:
                continue
            d = m.distance(pt)
            if d > radius:
                continue
            items.append({'ll': g, 'm': m, 'dist': d, 'provider': f['source'], 'dataset': f['dataset'], 'props': f['props']})
        except Exception:
            continue
    clusters = []
    for it in sorted(items, key=lambda i: (-quality(i['dataset']), i['m'].area)):
        for c in clusters:
            if iou(c['m'], it['m']) > MERGE_IOU:
                c['members'].append(it)
                break
        else:
            clusters.append({'ll': it['ll'], 'm': it['m'], 'dist': it['dist'], 'members': [it]})
    for c in clusters:
        mem = c['members']
        c['providers'] = sorted({m['provider'] for m in mem})
        c['sources'] = sorted({'{}:{}'.format(m['provider'], m['dataset']) for m in mem})
        c['rep_quality'] = max(quality(m['dataset']) for m in mem)
        c['area'] = c['m'].area
        c['contains'] = bool(c['m'].covers(pt))
        ov = next((m['props'] for m in mem if m['provider'] == 'overture'), {})
        c['overture'] = ov
        s = W['contain'] if c['contains'] else -W['dist'] * c['dist']
        if len(c['providers']) > 1:
            s += W['agree']
        s += W['quality'] * c['rep_quality'] / 3.0
        s -= W['size'] * math.log(max(c['area'], 10.0))
        c['score'] = s
    clusters.sort(key=lambda c: -c['score'])
    if not clusters:
        return None, {'n_candidates': 0, 'n_containing': 0}, []
    best = clusters[0]
    info = {'n_candidates': len(clusters), 'n_containing': sum(c['contains'] for c in clusters),
            'margin': best['score'] - clusters[1]['score'] if len(clusters) > 1 else best['score']}
    return best, info, clusters


def process_group(key, pois, radius, release, use_vida, use_overture):
    country = key[0]
    lats, lons = [p['lat'] for p in pois], [p['lon'] for p in pois]
    padlat = radius / 110000.0 * 1.2
    padlon = radius / (110000.0 * max(math.cos(math.radians(max(abs(min(lats)), abs(max(lats))))), 0.01)) * 1.2
    bounds = (min(lons) - padlon, min(lats) - padlat, max(lons) + padlon, max(lats) + padlat)
    feats, errors = [], {}
    avail = {'vida': False, 'overture': False}
    if use_vida:
        try:
            v = fetch_vida(country, bounds)
            feats += v
            avail['vida'] = True
        except Exception as e:
            errors['vida'] = '{}: {}'.format(type(e).__name__, str(e)[:120])
    if use_overture:
        try:
            o = fetch_overture(release, bounds)
            feats += o
            avail['overture'] = True
        except Exception as e:
            errors['overture'] = '{}: {}'.format(type(e).__name__, str(e)[:120])
    out = []
    now = datetime.now(timezone.utc).isoformat()
    for p in pois:
        rec = {'poi_id': p['poi_id'], 'name': p['name'], 'country': country, 'address': p['address'],
               'latitude': p['lat'], 'longitude': p['lon'], 'vida_ok': avail['vida'], 'overture_ok': avail['overture'],
               'fetch_errors': '; '.join('{}={}'.format(k, v) for k, v in errors.items()), 'queried_at_utc': now,
               'overture_release': release}
        if not any(avail.values()):
            rec.update(status='ERROR', confidence='none')
            out.append((rec, None, []))
            continue
        best, info, clusters = choose(p, feats, radius)
        if best is None:
            rec.update(status='NO_CANDIDATES', confidence='none', n_candidates=0, n_containing=0)
            out.append((rec, None, []))
            continue
        agree = len(best['providers']) > 1
        rec.update(status='CONTAINS_POINT' if best['contains'] else 'NEARBY_ONLY',
                   confidence=('high' if agree else 'medium') if best['contains'] else 'low',
                   sources='+'.join(best['sources']), providers_agree=agree, area_m2=round(best['area'], 1),
                   distance_m=round(best['dist'], 2), contains_poi_point=best['contains'], score=round(best['score'], 2),
                   margin=round(info['margin'], 2), n_candidates=info['n_candidates'], n_containing=info['n_containing'],
                   overture_class=best['overture'].get('class') or '', overture_subtype=best['overture'].get('subtype') or '',
                   height_m=best['overture'].get('height') or '', num_floors=best['overture'].get('num_floors') or '')
        out.append((rec, best['ll'], clusters))
    return key, out


# ----------------------------------------------------------------------------- main
def feature(geom, props):
    from shapely.geometry import mapping
    return {'type': 'Feature', 'geometry': mapping(geom), 'properties': props}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--input', required=True, type=Path)
    ap.add_argument('--out', type=Path, default=Path('polygon_result'))
    ap.add_argument('--country', default='', help='default ISO alpha-3 for rows without a country')
    ap.add_argument('--radius', type=float, default=75.0, help='search radius in metres (default 75)')
    ap.add_argument('--cell', type=float, default=0.05, help='grid size in degrees used to batch queries')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--release', default='', help='Overture release (default: latest)')
    ap.add_argument('--all-candidates', action='store_true', help='also write every merged candidate polygon')
    ap.add_argument('--no-vida', action='store_true')
    ap.add_argument('--no-overture', action='store_true')
    ap.add_argument('--limit', type=int, default=0)
    a = ap.parse_args(argv)

    pois = read_pois(a.input)
    if a.limit:
        pois = pois[:a.limit]
    run(pois, a.out, country=a.country, radius=a.radius, cell=a.cell, workers=a.workers, release=a.release,
        all_candidates=a.all_candidates, use_vida=not a.no_vida, use_overture=not a.no_overture)


def run(pois, out, country='', radius=75.0, cell=0.05, workers=4, release='', all_candidates=False,
        use_vida=True, use_overture=True, threads=False, progress=None, log=print):
    """Run the whole pipeline. threads=True runs in-process (reuses a warm Overture connection),
    which is what the web app uses. progress(done, total) is called after each query group."""
    if not pois:
        raise ValueError('No POIs to process')
    ids = [p['poi_id'] for p in pois]
    if len(set(ids)) != len(ids):
        raise ValueError('POI ids must be unique')
    pois = resolve_countries([dict(p) for p in pois], (country or '').upper())
    release = release or latest_release()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    groups = defaultdict(list)
    for p in pois:
        groups[(p['country'], math.floor(p['lat'] / cell), math.floor(p['lon'] / cell))].append(p)
    log('POIs {}, query groups {}, countries {}, Overture release {}'.format(
        len(pois), len(groups), sorted({p['country'] or '?' for p in pois}), release))
    if use_overture and not threads:
        log('Note: the first Overture query in each worker takes a few minutes while file metadata loads.')

    results = {}
    t0 = time.time()
    n_workers = max(1, min(workers, len(groups)))
    Pool = ThreadPoolExecutor if threads else ProcessPoolExecutor
    with Pool(n_workers) as ex:
        futs = {ex.submit(process_group, k, v, radius, release, use_vida, use_overture): k for k, v in groups.items()}
        for i, fu in enumerate(as_completed(futs), 1):
            try:
                key, res = fu.result()
                for rec, ll, clusters in res:
                    results[rec['poi_id']] = (rec, ll, clusters)
                log('[{}/{}] group {} done ({:.0f}s)'.format(i, len(groups), key, time.time() - t0))
            except Exception as e:
                log('[{}/{}] group {} FAILED: {}'.format(i, len(groups), futs[fu], e))
                for p in groups[futs[fu]]:
                    results[p['poi_id']] = ({'poi_id': p['poi_id'], 'name': p['name'], 'country': p['country'], 'status': 'ERROR',
                                             'confidence': 'none', 'fetch_errors': str(e)[:200]}, None, [])
            if progress:
                progress(i, len(groups))

    best_feats, cand_feats, rows = [], [], []
    for p in pois:
        rec, ll, clusters = results[p['poi_id']]
        rows.append(rec)
        if ll is not None:
            best_feats.append(feature(ll, rec))
        if all_candidates:
            for rank, c in enumerate(clusters, 1):
                cand_feats.append(feature(c['ll'], {'poi_id': p['poi_id'], 'rank': rank, 'score': round(c['score'], 2),
                                                    'sources': '+'.join(c['sources']), 'area_m2': round(c['area'], 1),
                                                    'distance_m': round(c['dist'], 2), 'contains_poi_point': c['contains']}))
    json.dump({'type': 'FeatureCollection', 'features': best_feats}, (out / 'best_polygons.geojson').open('w'), default=str)
    if all_candidates:
        json.dump({'type': 'FeatureCollection', 'features': cand_feats}, (out / 'candidates.geojson').open('w'), default=str)
    fields = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with (out / 'summary.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    from collections import Counter
    log('Done in {:.0f}s. POIs: {}'.format(time.time() - t0, len(rows)))
    log('status: {}'.format(dict(Counter(r['status'] for r in rows))))
    log('confidence: {}'.format(dict(Counter(r['confidence'] for r in rows))))
    log('Output: {}'.format(out.resolve()))
    return rows


if __name__ == '__main__':
    main()
