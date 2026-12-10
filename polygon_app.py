#!/usr/bin/env python3
"""Web app: upload POIs, fetch the best building polygon for each (VIDA + Overture), view on a map, download.

  .venv/bin/streamlit run polygon_app.py

The server warms up its Overture connection when it starts, so the first run does not pay the
multi-minute metadata load. Runs are saved in app_runs/<run id>/.
"""
import io
import threading
import time
import uuid
import zipfile
from pathlib import Path

import folium
import pandas as pd
import streamlit as st
from streamlit_folium import st_folium

import fetch_best_polygon as fbp

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / 'app_runs'
SAMPLE = ROOT / 'sample_10_pois.csv'
MAX_POIS = 5000
MAX_MAP_FEATURES = 2000
CONF_COLOR = {'high': '#1a9850', 'medium': '#f39c12', 'low': '#d73027', 'none': '#7f7f7f'}
TEMPLATE = pd.DataFrame({'poi_id': ['p1'], 'name': [''], 'lat': [None], 'lon': [None], 'country': ['']})

st.set_page_config(page_title='POI polygon fetcher', layout='wide')


# ------------------------------------------------------------------ server-wide state
@st.cache_resource
def server():
    state = {'warm': 'starting', 'warm_error': '', 'release': '', 'jobs': {}, 'lock': threading.Lock()}

    def warm():
        try:
            state['release'] = fbp.latest_release()
            state['warm'] = 'warming'
            fbp.warm_up(state['release'])
            state['warm'] = 'ready'
        except Exception as e:
            state['warm'], state['warm_error'] = 'error', str(e)[:200]
    threading.Thread(target=warm, daemon=True).start()
    return state


def start_job(srv, pois, opts):
    job_id = time.strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:4]
    job = {'id': job_id, 'status': 'running', 'done': 0, 'total': 1, 'log': [], 'error': '', 'out': RUNS / job_id,
           'n': len(pois), 'started': time.time(), 'finished': None}
    srv['jobs'][job_id] = job

    def target():
        try:
            fbp.run(pois, job['out'], country=opts['country'], radius=opts['radius'], workers=opts['workers'],
                    release=srv['release'] or '', all_candidates=opts['candidates'], threads=True,
                    progress=lambda d, t: job.update(done=d, total=t), log=lambda m: job['log'].append(m))
            job['status'] = 'done'
        except Exception as e:
            job['status'], job['error'] = 'error', '{}: {}'.format(type(e).__name__, e)
        job['finished'] = time.time()
    threading.Thread(target=target, daemon=True).start()
    return job_id


# ------------------------------------------------------------------ input
def clean_table(df):
    df = df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    df = df.dropna(subset=['lat', 'lon'], how='any')
    rows = []
    for i, r in df.iterrows():
        try:
            lat, lon = float(r['lat']), float(r['lon'])
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        rows.append({'poi_id': str(r.get('poi_id') or 'p{}'.format(i)).strip(), 'name': str(r.get('name') or ''),
                     'lat': lat, 'lon': lon, 'country': str(r.get('country') or '').strip().upper(),
                     'address': str(r.get('address') or '')})
    return rows


def pois_from_upload(f):
    path = RUNS / '_uploads' / (uuid.uuid4().hex[:8] + '_' + Path(f.name).name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f.getvalue())
    return fbp.read_pois(path)


# ------------------------------------------------------------------ results
def build_map(out_dir, show_candidates):
    import json
    summary = pd.read_csv(out_dir / 'summary.csv', dtype=str).fillna('')
    best = json.load(open(out_dir / 'best_polygons.geojson'))
    feats = best['features'][:MAX_MAP_FEATURES]
    m = folium.Map(tiles=None, control_scale=True)
    folium.TileLayer('OpenStreetMap', name='Street map').add_to(m)
    folium.TileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
                     attr='Esri World Imagery', name='Satellite (view only)', show=False).add_to(m)
    fields = ['poi_id', 'name', 'status', 'confidence', 'sources', 'area_m2', 'distance_m', 'overture_class']
    for conf in ('high', 'medium', 'low'):
        sub = [f for f in feats if f['properties'].get('confidence') == conf]
        if not sub:
            continue
        folium.GeoJson({'type': 'FeatureCollection', 'features': sub}, name='Polygons: {} confidence'.format(conf),
                       style_function=lambda f, c=CONF_COLOR[conf]: {'color': c, 'weight': 2, 'fillColor': c, 'fillOpacity': 0.35},
                       tooltip=folium.GeoJsonTooltip(fields=fields, localize=True, sticky=True),
                       popup=folium.GeoJsonPopup(fields=fields + ['providers_agree', 'n_candidates', 'height_m', 'num_floors'])).add_to(m)
    if show_candidates and (out_dir / 'candidates.geojson').exists():
        cand = json.load(open(out_dir / 'candidates.geojson'))
        folium.GeoJson({'type': 'FeatureCollection', 'features': cand['features'][:MAX_MAP_FEATURES * 4]},
                       name='All candidates', show=False,
                       style_function=lambda f: {'color': '#555', 'weight': 1, 'fillOpacity': 0.05},
                       tooltip=folium.GeoJsonTooltip(fields=['poi_id', 'rank', 'sources', 'area_m2', 'contains_poi_point'])).add_to(m)
    pts = folium.FeatureGroup(name='POI points')
    bounds = []
    for _, r in summary.iterrows():
        try:
            lat, lon = float(r['latitude']), float(r['longitude'])
        except ValueError:
            continue
        bounds.append([lat, lon])
        folium.CircleMarker([lat, lon], radius=4, color='#000', weight=1, fill=True, fill_color='#fff', fill_opacity=1,
                            tooltip='{} ({})'.format(r.get('name') or r['poi_id'], r.get('status', ''))).add_to(pts)
    pts.add_to(m)
    if bounds:
        m.fit_bounds(bounds, max_zoom=19)
    folium.LayerControl(collapsed=False).add_to(m)
    return m, summary, len(best['features']) > MAX_MAP_FEATURES


def zip_bytes(out_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in out_dir.iterdir():
            z.write(p, p.name)
    return buf.getvalue()


def show_results(job):
    out = job['out']
    m, summary, truncated = build_map(out, (out / 'candidates.geojson').exists())
    c = summary['status'].value_counts().to_dict()
    cols = st.columns(5)
    cols[0].metric('POIs', len(summary))
    cols[1].metric('Contain the point', c.get('CONTAINS_POINT', 0))
    cols[2].metric('Nearby only', c.get('NEARBY_ONLY', 0))
    cols[3].metric('No building', c.get('NO_CANDIDATES', 0))
    cols[4].metric('Errors', c.get('ERROR', 0))
    if truncated:
        st.info('The map shows the first {} polygons. Download the full file below.'.format(MAX_MAP_FEATURES))
    st_folium(m, height=620, use_container_width=True, returned_objects=[], key='map_' + job['id'])
    st.caption('Green = both VIDA and Overture agree and contain the point. Orange = contains the point, one source. '
               'Red = nearest building only. Use the layer control to switch to satellite or show all candidates.')
    show_cols = [c for c in ['poi_id', 'name', 'country', 'status', 'confidence', 'sources', 'area_m2', 'distance_m',
                             'n_candidates', 'overture_class', 'height_m', 'fetch_errors'] if c in summary.columns]
    st.dataframe(summary[show_cols], width='stretch', hide_index=True)
    d1, d2, d3 = st.columns(3)
    d1.download_button('Download polygons (GeoJSON)', (out / 'best_polygons.geojson').read_bytes(),
                       file_name='best_polygons.geojson', mime='application/geo+json')
    d2.download_button('Download table (CSV)', (out / 'summary.csv').read_bytes(), file_name='summary.csv', mime='text/csv')
    d3.download_button('Download everything (zip)', zip_bytes(out), file_name='polygon_run_{}.zip'.format(job['id']), mime='application/zip')


# ------------------------------------------------------------------ page
def main():
    srv = server()
    st.title('POI polygon fetcher')
    st.write('Upload points, get the best building outline for each from **VIDA** and **Overture Maps**, check it on the map and download it.')

    with st.sidebar:
        st.header('Options')
        radius = st.slider('Search radius (m)', 20, 200, 75, 5)
        country = st.text_input('Default country (ISO alpha-3, optional)', '', help='Used for rows without a country. If empty, the country is detected from the coordinates.').strip().upper()
        workers = st.slider('Parallel queries', 1, 8, 4)
        candidates = st.checkbox('Keep all candidate polygons (map layer)', value=True)
        st.divider()
        w = srv['warm']
        if w == 'ready':
            st.success('Overture data connection is warm (release {}).'.format(srv['release']))
        elif w == 'error':
            st.error('Warm-up failed: {}'.format(srv['warm_error']))
        else:
            st.warning('Warming up the Overture connection (a few minutes after server start). You can start a run now, '
                       'but it will wait for the first query.')

    tab_up, tab_edit = st.tabs(['Upload a file', 'Type or paste points'])
    pois = []
    with tab_up:
        f = st.file_uploader('CSV or GeoJSON of points', type=['csv', 'geojson', 'json'])
        st.caption('Needs an id and latitude/longitude columns (poi_id, lat, lon). Optional: name, country, address.')
        use_sample = st.checkbox('Use the 10-POI sample instead (6 Australian POIs, 4 landmarks in UK, US, India, Kenya)')
        try:
            if f is not None:
                pois = pois_from_upload(f)
            elif use_sample and SAMPLE.exists():
                pois = fbp.read_pois(SAMPLE)
        except SystemExit as e:
            st.error(str(e))
        except Exception as e:
            st.error('Could not read the file: {}'.format(e))
    with tab_edit:
        df = st.data_editor(TEMPLATE, num_rows='dynamic', width='stretch', key='editor',
                            column_config={'lat': st.column_config.NumberColumn('lat', format='%.6f'),
                                           'lon': st.column_config.NumberColumn('lon', format='%.6f')})
        typed = clean_table(df)
        if typed and not pois:
            pois = typed
    if pois:
        st.write('**{}** points ready. Countries: {}'.format(len(pois), ', '.join(sorted({p['country'] or 'auto-detect' for p in pois}))))

    if st.button('Fetch polygons', type='primary', disabled=not pois):
        ids = [p['poi_id'] for p in pois]
        if len(pois) > MAX_POIS:
            st.error('Too many points for the app ({}). Use fetch_best_polygon.py on the command line for more than {}.'.format(len(pois), MAX_POIS))
        elif len(set(ids)) != len(ids):
            st.error('POI ids must be unique.')
        else:
            st.session_state['job'] = start_job(srv, pois, {'radius': radius, 'country': country, 'workers': workers, 'candidates': candidates})
            st.rerun()

    jid = st.session_state.get('job')
    job = srv['jobs'].get(jid) if jid else None
    if job:
        st.divider()
        if job['status'] == 'running':
            elapsed = time.time() - job['started']
            st.progress(job['done'] / max(job['total'], 1), text='Fetching... {}/{} query groups, {:.0f}s'.format(job['done'], job['total'], elapsed))
            with st.expander('Log'):
                st.code('\n'.join(job['log'][-15:]) or 'Waiting for the first query...')
            time.sleep(2)
            st.rerun()
        elif job['status'] == 'error':
            st.error(job['error'])
        else:
            st.success('Finished {} POIs in {:.0f}s. Saved in {}'.format(job['n'], job['finished'] - job['started'], job['out']))
            show_results(job)


main()
