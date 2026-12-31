#!/usr/bin/env python3
"""Builds the offline navigation packages of the Tespit apps: Valhalla routing tiles, car only.

Esat, 30.11.2026: "Dann Auto. Mach es für alle Länder wo ich bereits offline Karte habe". Runs in GitHub Actions
(`.github/workflows/offline-routing.yml`); nothing of it is built or stored on a Mac.

- **One package per country**, built from the country's Geofabrik extract (OpenStreetMap data, ODbL), so a route
  across the regions of a country works. Every map package of `offline-maps.json` points to the routing package that
  covers it (`maps`). A country without an extract of its own uses the smallest country extract that covers it
  (Vatican and San Marino: Italy). A country larger than PBF_LIMIT uses the extracts in SPLIT (USA: Geofabrik's five
  regions), each map package goes to the part it overlaps most. Places in no extract (small Caribbean islands) are cut
  out of their continent extract into one package.
- **Valhalla 3.9.2**, the version of the apps' library (valhalla-mobile 0.6.6). Only what cars use: no pedestrian,
  bicycle, platform or construction edges (probe Switzerland: 388 MB instead of 660 MB, same car routes). With admin
  areas (driving side, country crossings), without time zones and heights.
- **Release** `routing-<date>`: `<id>.valhalla.tar.gz` per package (the apps unpack it to `<id>.valhalla.tar`).
  `offline-routing.json` on main lists them; like `offline-maps.json` it carries no URLs.

Commands:
- `plan --tag TAG [--only id,id]`: writes `dist/routing/plan.json` and prints `buckets=[…]` for `$GITHUB_OUTPUT`.
- `build ID,ID,… [--last]`: builds these packages with docker, uploads them into the plan's release, writes
  `dist/routing/result-<id>.json`. A machine Geofabrik refuses gives up at once (see `reachable`).
- `rest`: prints `buckets=[…]` of the planned packages without a result, for the next wave on new machines.
- `runtime-config IN OUT`: the config the apps bundle (paths empty; the apps set `mjolnir.tile_extract`).
- `manifest`: merges plan and results into `offline-routing.json`; packages not rebuilt keep their entries.

Needs Shapely 2.1.2 for `plan`; docker, pigz and osmium-tool for `build`.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

B = Path(__file__).resolve().parent
OUT = B / 'dist' / 'routing'
# The runner's second disk (/mnt) has the room for Canada's build; locally next to the script.
WORK = Path(os.environ.get('ROUTING_WORK', B / 'work-routing'))
CATALOG = B / 'offline-routing.json'
MAP_CATALOG = B / 'offline-maps.json'
MAP_AREAS = B / 'package-areas.geojson'
INDEX = 'https://download.geofabrik.de/index-v1.json'
USER_AGENT = 'tespit-map-data offline routing builder (github.com/gena3ekiller/tespit-map-data)'
VALHALLA_IMAGE = os.environ.get('VALHALLA_IMAGE', 'ghcr.io/valhalla/valhalla:3.9.2')
VALHALLA_VERSION = '3.9.2'
# Geofabrik's containers: never a package of their own.
CONTAINERS = {'africa', 'asia', 'australia-oceania', 'central-america', 'europe', 'north-america', 'south-america'}
# A country above this (OSM data) is built from the parts below. Switzerland: 552 MB OSM, 388 MB tiles, 156 MB gzip.
# Canada (6.5 GB, mostly imported buildings that a car graph leaves out) stays one package.
PBF_LIMIT = 7_000_000_000
# A part is a Geofabrik extract or a group of them merged with osmium (30.11.2026: us-midwest came to 1.44 GB packed from
# 2.5 GB OSM, so Geofabrik's us-south, 4.2 GB, would pass GitHub's 2 GB and is too much for a phone).
SPLIT = {'us': [
    'us-midwest', 'us-northeast', 'us-pacific',
    ('us-south-east', 'US South-East', ['us/alabama', 'us/delaware', 'us/district-of-columbia', 'us/florida', 'us/georgia',
                                         'us/kentucky', 'us/maryland', 'us/mississippi', 'us/north-carolina',
                                         'us/south-carolina', 'us/tennessee', 'us/virginia', 'us/west-virginia']),
    ('us-south-central', 'US South-Central', ['us/arkansas', 'us/louisiana', 'us/oklahoma', 'us/texas']),
    ('us-west-coast', 'US West Coast', ['us/california', 'us/oregon', 'us/washington']),
    ('us-mountain', 'US Mountain', ['us/arizona', 'us/colorado', 'us/idaho', 'us/montana', 'us/nevada', 'us/new-mexico',
                                    'us/utah', 'us/wyoming']),
]}
# GitHub allows 2 GiB per release file.
ASSET_LIMIT = 2_000_000_000
BUCKETS = 20
# Packages cut out of a continent extract, for places that have no extract of their own.
CUT_NAMES = {'central-america': ('caribbean-islands', 'Caribbean islands')}
# Valhalla switches for a car-only graph (all exist in 3.9.2; the probe printed them).
CAR_ONLY = ['include_pedestrian', 'include_bicycle', 'include_platforms', 'include_construction']


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value, compact=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=None if compact else 1,
                      separators=(',', ':') if compact else None, allow_nan=False) + '\n'
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(text, encoding='utf-8')
    temp.replace(path)


def fetch(url, timeout=120):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def content_length(url):
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, method='HEAD', headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(request, timeout=60) as response:
                return int(response.headers['Content-Length'])
        except Exception as error:  # noqa: BLE001 - retried, then reported
            log('HEAD', url, error)
            time.sleep(5 * (attempt + 1))
    raise SystemExit(f'no size for {url}')


# ---------------------------------------------------------------- plan

def plan(tag, only):
    from shapely import make_valid, union_all
    from shapely.geometry import mapping, shape
    from shapely.strtree import STRtree

    maps = read(MAP_CATALOG)['regions']
    areas = {f['properties']['id']: make_valid(shape(f['geometry'])) for f in read(MAP_AREAS)['features']}
    index = json.loads(fetch(INDEX))
    extracts, containers = {}, {}
    for feature in index['features']:
        props = feature['properties']
        if not feature.get('geometry'):
            continue
        geometry = make_valid(shape(feature['geometry']))
        entry = {
            'id': props['id'], 'name': props['name'], 'parent': props.get('parent'),
            'iso': props.get('iso3166-1:alpha2') or [], 'pbf': props['urls']['pbf'],
            'geometry': geometry, 'area': geometry.area,
        }
        (containers if props['id'] in CONTAINERS else extracts)[props['id']] = entry
    # Country extracts sit directly under a continent (or at the top, like Russia); the rest are regions of them.
    for extract in extracts.values():
        extract['country'] = extract['parent'] is None or extract['parent'] in CONTAINERS
    ids = list(extracts)
    tree = STRtree([extracts[i]['geometry'] for i in ids])

    def overlap(area, extract):
        return area.intersection(extract['geometry']).area / area.area if area.area else 0

    def smallest(candidates):
        return min(candidates, key=lambda e: e['area'], default=None)

    # The groups of SPLIT as extracts of their own: the members' outlines together, their files merged at the build.
    for parts in SPLIT.values():
        for part in parts:
            if isinstance(part, tuple):
                group_id, name, members = part
                geometry = union_all([extracts[m]['geometry'] for m in members])
                extracts[group_id] = {'id': group_id, 'name': name, 'parent': None, 'iso': [], 'country': False,
                                      'pbf': [extracts[m]['pbf'] for m in members], 'geometry': geometry, 'area': geometry.area}
    ids = list(extracts)
    tree = STRtree([extracts[i]['geometry'] for i in ids])

    chosen = {}  # map id -> extract id (before SPLIT)
    leftovers = []
    notes = []
    for row in maps:
        area = areas.get(row['id'])
        if area is None or area.is_empty:
            notes.append(f'{row["id"]}: no outline')
            continue
        hits = [extracts[ids[n]] for n in tree.query(area)]
        # 1. The country's own extract: a map package belongs to its country even where its rectangle reaches across
        #    the border (the Canadian split packages).
        own = [(overlap(area, e), e) for e in hits if row['country'] in e['iso'] and e['country']]
        pick = smallest(e for share, e in own if share >= 0.5)
        if pick is None and own:
            share, best = max(own, key=lambda t: t[0])
            # Natural Earth's Monaco lies mostly beside Geofabrik's: any real overlap counts.
            pick = best if share >= 0.05 else None
        # 2. A country extract around it (Monaco, Kosovo, Vatican in Italy).
        if pick is None:
            point = area.representative_point()
            around = [e for e in hits if e['country'] and e['geometry'].contains(point)]
            # A real country before a group such as "alps" or "dach".
            pick = smallest(e for e in around if e['iso']) or smallest(around)
        # 3. Any extract that covers most of it.
        if pick is None:
            pick = smallest(e for e in hits if overlap(area, e) >= 0.8)
        if pick is None:
            leftovers.append(row)
            continue
        chosen[row['id']] = pick['id']

    packages = {}
    for map_id, extract_id in chosen.items():
        target = extract_id
        if extract_id in SPLIT:
            parts = [extracts[p[0] if isinstance(p, tuple) else p] for p in SPLIT[extract_id]]
            target = max(parts, key=lambda e: overlap(areas[map_id], e))['id']
        package = packages.setdefault(target, {'countries': set(), 'maps': []})
        package['maps'].append(map_id)
        package['countries'].add(next(r['country'] for r in maps if r['id'] == map_id))

    # 4. Places in no extract (the small Caribbean islands): cut out of the continent extract that has them, one
    #    package. Only continents in CUT_NAMES: the rest (Bouvet, South Georgia, Chagos, the French Southern
    #    Territories) have no roads to route on and would need a whole continent download.
    cuts = {}
    for row in leftovers:
        area = areas[row['id']]
        container = smallest(c for c in containers.values() if c['id'] in CUT_NAMES and overlap(area, c) >= 0.5)
        if container is None:
            notes.append(f'{row["id"]} ({row["country"]}): no extract covers it')
            continue
        cuts.setdefault(container['id'], []).append(row)
    rows = []
    for container_id, members in sorted(cuts.items()):
        container = containers[container_id]
        package_id, name = CUT_NAMES[container_id]
        cut = union_all([areas[r['id']].buffer(0.05) for r in members]).simplify(0.01)
        w, s, e, n = cut.bounds
        rows.append({
            'id': package_id, 'name': name, 'source': container['pbf'], 'cut': mapping(cut),
            'countries': sorted({r['country'] for r in members}), 'maps': sorted(r['id'] for r in members),
            'bbox': [round(w, 4), round(s, 4), round(e, 4), round(n, 4)],
        })
        for r in members:
            chosen[r['id']] = package_id

    taken = {r['id'] for r in rows}
    for extract_id, package in sorted(packages.items()):
        extract = extracts[extract_id]
        w, s, e, n = extract['geometry'].bounds
        # Geofabrik names its US states „us/texas“; a package id is a plain word for file names and the apps.
        package_id = extract_id.rsplit('/', 1)[-1]
        if package_id in taken:
            package_id = extract_id.replace('/', '-')
        taken.add(package_id)
        rows.append({
            'id': package_id, 'name': extract['name'], 'source': extract['pbf'],
            'countries': sorted(package['countries']), 'maps': sorted(package['maps']),
            'bbox': [round(w, 4), round(s, 4), round(e, 4), round(n, 4)],
        })
    rows.sort(key=lambda r: r['id'])
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        sizes = pool.map(lambda r: sum(content_length(u) for u in (r['source'] if isinstance(r['source'], list) else [r['source']])), rows)
        for row, size in zip(rows, sizes):
            row['osmBytes'] = size
    too_big = [f'{r["id"]} {r["osmBytes"] / 1e9:.1f} GB' for r in rows if r['osmBytes'] > PBF_LIMIT and 'cut' not in r]
    if too_big:
        raise SystemExit('split these in SPLIT first: ' + ', '.join(too_big))

    wanted = [r for r in rows if not only or r['id'] in only]
    unknown = sorted(set(only) - {r['id'] for r in rows})
    if unknown:
        raise SystemExit('unknown package ids: ' + ', '.join(unknown))
    buckets = bucketed(wanted)
    write(OUT / 'plan.json', {'tag': tag, 'date': tag.removeprefix('routing-'), 'packages': rows,
                              'wanted': [r['id'] for r in wanted],
                              'notes': notes})
    missing = sorted({r['id'] for r in maps} - set(chosen))
    log(f'{len(rows)} packages for {len(chosen)} of {len(maps)} map packages, '
        f'{sum(r["osmBytes"] for r in rows if "cut" not in r) / 1e9:.1f} GB OSM data; '
        f'building {len(wanted)} in {len(buckets)} buckets')
    for note in notes:
        log('note:', note)
    log('map packages without navigation:', ', '.join(missing) or 'none')
    print_buckets(buckets)


def bucketed(rows):
    """Longest first into the emptiest bucket: the buckets end at about the same time."""
    count = min(BUCKETS, len(rows))
    buckets, load = [[] for _ in range(count)], [0] * count
    for row in sorted(rows, key=lambda r: -r['osmBytes']):
        n = load.index(min(load))
        buckets[n].append(row['id'])
        load[n] += row['osmBytes']
    return buckets


def print_buckets(buckets):
    print('buckets=' + json.dumps([','.join(b) for b in buckets]))
    print(f'count={len(buckets)}')


def rest():
    """What the waves before left: refused machines and failed builds."""
    data = read(OUT / 'plan.json')
    done = {p.stem.removeprefix('result-') for p in OUT.glob('result-*.json')}
    missing = [r for r in data['packages'] if r['id'] in data['wanted'] and r['id'] not in done]
    log('still missing:', ', '.join(r['id'] for r in missing) or 'none')
    print_buckets(bucketed(missing))


# ---------------------------------------------------------------- build

def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def run(command, **kwargs):
    log('$', ' '.join(map(str, command)))
    subprocess.run(command, check=True, **kwargs)


BUILD_SCRIPT = r'''
set -eu
id=$1
valhalla_build_config --mjolnir-tile-dir /work/tiles --mjolnir-tile-extract /work/$id.valhalla.tar \
  --mjolnir-admin /work/admins.sqlite --mjolnir-concurrency "$(nproc)" > /work/valhalla.json
python3 - /work/valhalla.json <<'PY'
import json, sys
path = sys.argv[1]
config = json.load(open(path))
for key in %s:
    if key not in config["mjolnir"]:
        raise SystemExit("no mjolnir.%%s in this Valhalla" %% key)
    config["mjolnir"][key] = False
json.dump(config, open(path, "w"), indent=1)
PY
valhalla_build_admins -c /work/valhalla.json /work/data.osm.pbf
valhalla_build_tiles -c /work/valhalla.json /work/data.osm.pbf
valhalla_build_extract -c /work/valhalla.json -v
''' % json.dumps(CAR_ONLY)


SOURCE_MIRROR = 'routing-sources'


def mirrored(url, target, previous):
    """An extract Geofabrik's file server would not hand to GitHub's runners (India and Hungary, three runs on
    30.11.2026, every attempt refused) can lie in this repository's release `routing-sources`, under its Geofabrik
    file name, put there from a machine Geofabrik serves. The last resort of the last wave (31.12.2026: it was taken
    first, so India would have stayed at 30.11. forever), and only when it is newer than the published package."""
    name = url.rsplit('/', 1)[-1]
    try:
        listed = subprocess.run(['gh', 'release', 'view', SOURCE_MIRROR, '--json', 'assets'], check=True, capture_output=True,
                                text=True, timeout=120)
        date = next((a['updatedAt'][:10] for a in json.loads(listed.stdout)['assets'] if a['name'] == name), None)
        if date is None or date <= previous:
            return False
        subprocess.run(['gh', 'release', 'download', SOURCE_MIRROR, '--pattern', name, '--output', str(target), '--clobber'],
                       check=True, capture_output=True, timeout=3600)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False
    log(f'{name}: from the release {SOURCE_MIRROR}, put there on {date}')
    return target.exists() and target.stat().st_size > 0


CURL = ['curl', '-fsSL', '--connect-timeout', '15', '-A', USER_AGENT]


def reachable(last):
    """Geofabrik refuses single GitHub machines altogether („curl: (7) Failed to connect“), and waiting on the same
    machine does not help (26.12.2026: 31 of 199 road packs). So a refused machine gives up after three tries in half a
    minute and its packages run on a new one; the last wave keeps trying for about half an hour."""
    pauses = [5, 10] + ([60, 120, 300, 600, 600] if last else [])
    for pause in pauses + [None]:
        if subprocess.run([*CURL, '--max-time', '120', '-o', os.devnull, INDEX.replace('index-v1', 'index-v1-nogeom')]).returncode == 0:
            return True
        if pause is not None:
            time.sleep(pause)
    return False


def download(url, target, last, previous):
    try:
        run([*CURL, '--retry', '6' if last else '2', '--retry-delay', '60' if last else '10', '--retry-all-errors',
             '--speed-limit', '20000', '--speed-time', '120', '-o', str(target), url])
    except subprocess.CalledProcessError:
        if not last or not mirrored(url, target, previous):
            raise


def build_one(row, tag, last, previous):
    work = WORK / row['id']
    if work.exists():
        run(['rm', '-rf', str(work)])
    work.mkdir(parents=True)
    started = time.time()
    if 'cut' in row:
        download(row['source'], work / 'whole.osm.pbf', last, previous)
        write(work / 'cut.geojson', {'type': 'Feature', 'properties': {}, 'geometry': row['cut']})
        run(['osmium', 'extract', '-p', str(work / 'cut.geojson'), '-s', 'smart', '--overwrite',
             '-o', str(work / 'data.osm.pbf'), str(work / 'whole.osm.pbf')])
        (work / 'whole.osm.pbf').unlink()
    elif isinstance(row['source'], list):
        parts = []
        for n, url in enumerate(row['source']):
            parts.append(work / f'part{n}.osm.pbf')
            download(url, parts[-1], last, previous)
        run(['osmium', 'merge', '--overwrite', '-o', str(work / 'data.osm.pbf')] + [str(p) for p in parts])
        for part in parts:
            part.unlink()
    else:
        download(row['source'], work / 'data.osm.pbf', last, previous)
    (work / 'build.sh').write_text(BUILD_SCRIPT, encoding='utf-8')
    run(['docker', 'run', '--rm', '--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/work',
         '-v', f'{work}:/work', '-w', '/work', VALHALLA_IMAGE, 'bash', '/work/build.sh', row['id']],
        stdout=sys.stderr)
    tar = work / f'{row["id"]}.valhalla.tar'
    packed = work / f'{row["id"]}.valhalla.tar.gz'
    with open(packed, 'wb') as handle:
        run(['pigz', '-9', '-c', str(tar)], stdout=handle)
    size = packed.stat().st_size
    if size > ASSET_LIMIT:
        raise SystemExit(f'{row["id"]}: {size} bytes packed, above the release file limit; split it')
    result = {'id': row['id'], 'file': packed.name, 'size': size, 'sha256': sha256(packed),
              'unpackedSize': tar.stat().st_size, 'tag': tag, 'seconds': round(time.time() - started)}
    for attempt in range(4):
        try:
            run(['gh', 'release', 'upload', tag, str(packed), '--clobber'])
            break
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            time.sleep(30 * (attempt + 1))
    write(OUT / f'result-{row["id"]}.json', result)
    log(f'{row["id"]}: {result["unpackedSize"] / 1e6:.0f} MB tiles, {size / 1e6:.0f} MB packed, {result["seconds"]} s')
    run(['rm', '-rf', str(work)])


def build(ids, last):
    data = read(OUT / 'plan.json')
    rows = {r['id']: r for r in data['packages']}
    published = {p['id']: p['tag'].removeprefix('routing-') for p in read(CATALOG)['packages']} if CATALOG.exists() else {}
    if not reachable(last):
        # In the last wave the mirror may still have them.
        log('Geofabrik refuses this machine' + ('' if last else ', left for the next wave: ' + ', '.join(ids)))
        if not last:
            return
    failed = []
    for package_id in ids:
        try:
            build_one(rows[package_id], data['tag'], last, published.get(package_id, ''))
        except (subprocess.CalledProcessError, SystemExit) as error:
            log(f'{package_id} FAILED: {error}')
            failed.append(package_id)
            run(['rm', '-rf', str(WORK / package_id)])
    if failed:
        log('failed: ' + ', '.join(failed))
        if last:
            raise SystemExit(1)


# ---------------------------------------------------------------- config and manifest

def runtime_config(source, target):
    """The generated config with everything that points at files emptied: the apps set tile_extract themselves."""
    config = read(source)
    mjolnir = config['mjolnir']
    for key in CAR_ONLY:
        mjolnir[key] = False
    for key in ['tile_extract', 'tile_dir', 'admin', 'timezone', 'traffic_extract', 'landmarks', 'tile_url']:
        if key in mjolnir:
            mjolnir[key] = ''
    if 'additional_data' in config:
        config['additional_data']['elevation'] = ''
    mjolnir['concurrency'] = 1
    write(target, config)


def manifest():
    data = read(OUT / 'plan.json')
    results = {p.stem.removeprefix('result-'): read(p) for p in OUT.glob('result-*.json')}
    previous = {p['id']: p for p in read(CATALOG)['packages']} if CATALOG.exists() else {}
    packages = []
    for row in data['packages']:
        result = results.get(row['id'])
        if result:
            packages.append({
                'id': row['id'], 'name': row['name'], 'countries': row['countries'], 'maps': row['maps'],
                'file': result['file'], 'size': result['size'], 'unpackedSize': result['unpackedSize'],
                'sha256': result['sha256'], 'bbox': row['bbox'], 'tag': result['tag'],
            })
        elif row['id'] in previous:
            # Not rebuilt (or failed) this time: the last package stays, with this plan's map list.
            packages.append({**previous[row['id']], 'countries': row['countries'], 'maps': row['maps']})
    write(CATALOG, {
        'schema': 1,
        'enabled': True,
        'minAppVersion': '1.1.24',
        'dataDate': max((p['tag'] for p in packages), default=data['tag']).removeprefix('routing-'),
        'engine': f'valhalla {VALHALLA_VERSION}',
        'costing': 'auto',
        'attribution': '© OpenStreetMap contributors (ODbL), extracts by Geofabrik, routing by Valhalla',
        'packages': packages,
    })
    log(f'{len(packages)} packages in {CATALOG.name}; {len(results)} built now')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--tag', required=True)
    p.add_argument('--only', default='')
    p = sub.add_parser('build')
    p.add_argument('ids')
    p.add_argument('--last', action='store_true')
    sub.add_parser('rest')
    p = sub.add_parser('runtime-config')
    p.add_argument('source')
    p.add_argument('target')
    sub.add_parser('manifest')
    args = parser.parse_args()
    if args.command == 'plan':
        plan(args.tag, {i.strip() for i in args.only.split(',') if i.strip()})
    elif args.command == 'build':
        build([i for i in args.ids.split(',') if i], args.last)
    elif args.command == 'rest':
        rest()
    elif args.command == 'runtime-config':
        runtime_config(args.source, args.target)
    else:
        manifest()


if __name__ == '__main__':
    main()
