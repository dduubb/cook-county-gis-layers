"""Read public Cook County polygons and build versioned, static overlays."""
from pathlib import Path
from datetime import datetime, timezone
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import uuid
import zipfile

from osgeo import gdal, ogr, osr
import pyarrow as pa
import pyarrow.parquet as pq

gdal.UseExceptions()
ogr.UseExceptions()
ROOT = Path(__file__).resolve().parent
SETTINGS = json.loads((ROOT/'config/layers.json').read_text())
SERVICE = SETTINGS['service']
LAYERS = SETTINGS['layers']
FORMATS = {'geojson':'data.geojson', 'geoparquet':'data.parquet', 'pmtiles':'data.pmtiles'}


def check(ok, message):
    if not ok:
        raise ValueError(message)


def utc():
    return datetime.now(timezone.utc).isoformat()


def save(path, obj, pretty=True):
    path.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False,
                               indent=2 if pretty else None, sort_keys=True)+'\n')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fetch(url, **params):
    target = url + '?' + urllib.parse.urlencode({'f':'json', **params})
    raw = subprocess.check_output(['curl','-fsSL','--retry','3','--max-time','120',target])
    result = json.loads(raw)
    check('error' not in result, f"GIS error for {url}: {result.get('error')}")
    check(not result.get('exceededTransferLimit'), 'Incomplete GIS response')
    return result


def select(selector):
    found = []
    for c in LAYERS:
        for key in ('id', 'category'):
            check(re.fullmatch('[a-z][a-z0-9_]*',c[key]), 'Invalid layer or category')
        check(c['label'] in c['fields'], 'Label field is missing')
        check(c.get('source_type', 'arcgis') in ('arcgis', 'socrata_geospatial_zip'),
              'Unsupported source type')
        if c.get('source_type') == 'socrata_geospatial_zip':
            check(c['key_field'] in c['fields'], 'Stable source key is not included in fields')
        if selector in ('all',c['id'],c['category']):
            found.append(c)
    check(found and len({c['id'] for c in found})==len(found), 'Empty or duplicate layer selection')
    return found


def get_ids(url):
    ids = fetch(url+'/query',where='1=1',returnIdsOnly='true')['objectIds']
    check(ids and len(ids)==len(set(ids)), 'Empty or duplicate source IDs')
    return sorted(ids)


def reconcile(expected, actual):
    check(len(actual)==len(expected) and set(actual)==set(expected), 'Source ID mismatch or duplicates')


def extract(c, dest):
    if c.get('source_type') == 'socrata_geospatial_zip':
        return extract_geospatial_zip(c, dest)
    url = SERVICE+'/'+str(c['layer'])
    meta = fetch(url)
    check(meta['name']==c['name'] and meta['geometryType']=='esriGeometryPolygon', 'Source layer changed')
    fields = ['OBJECTID','GlobalID',*c['fields']]
    check(set(fields) <= {f['name'] for f in meta['fields']}, 'Source schema changed')
    ids = get_ids(url)
    size = meta['maxRecordCount'] if len(ids) <= meta['maxRecordCount'] else 200
    features = []
    for start in range(0,len(ids),size):
        page = ids[start:start+size]
        query = {'where':'1=1'} if len(page)==len(ids) else {'objectIds':','.join(map(str,page))}
        result = fetch(url+'/query',f='geojson',**query, orderByFields='OBJECTID',
                       outFields=','.join(fields),outSR=4326,returnGeometry='true')
        reconcile(page, [f['properties']['OBJECTID'] for f in result['features']])
        features.extend(result['features'])
    reconcile(ids,get_ids(url))
    features.sort(key=lambda f:f['properties']['OBJECTID'])
    check(all(set(f['properties'])==set(fields) for f in features),'Unexpected attributes')
    save(dest/'source.geojson',dict(type='FeatureCollection',features=features),False)
    save(dest/'metadata.json',meta)
    return features


def read_geospatial_zip(c, archive, dest):
    with zipfile.ZipFile(archive) as source:
        shapefiles = [name for name in source.namelist()
                      if name.lower().endswith('.shp') and not name.startswith('/')]
    check(len(shapefiles)==1, 'Expected exactly one shapefile in the source archive')
    dataset = gdal.OpenEx(f'/vsizip/{archive}/{shapefiles[0]}', gdal.OF_VECTOR)
    check(dataset is not None and dataset.GetLayerCount()==1, 'Could not read source shapefile')
    layer = dataset.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_names = {definition.GetFieldDefn(i).GetName().casefold():
                   definition.GetFieldDefn(i).GetName() for i in range(definition.GetFieldCount())}
    check(all(name.casefold() in field_names for name in c['fields']),
          'Source schema changed')
    key_field = c['key_field']
    check(key_field.casefold() in field_names, 'Stable source key is missing')
    source_srs = layer.GetSpatialRef()
    check(source_srs is not None, 'Source shapefile has no coordinate reference system')
    target_srs = osr.SpatialReference()
    target_srs.ImportFromEPSG(4326)
    source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transform = osr.CoordinateTransformation(source_srs, target_srs)
    raw_features = []
    keys = set()
    for feature in layer:
        attrs = {name: feature.GetField(field_names[name.casefold()]) for name in c['fields']}
        value = attrs[key_field]
        check(isinstance(value, str), 'Missing or invalid stable source key')
        key = value.strip()
        stable_key = key.casefold()
        check(stable_key and stable_key not in keys, 'Missing or duplicate stable source key')
        keys.add(stable_key)
        geometry = feature.GetGeometryRef()
        check(geometry is not None, f'Missing polygon {key}')
        geometry = geometry.Clone()
        check(geometry.Transform(transform)==0, f'Could not transform polygon {key}')
        raw_features.append((key, stable_key, attrs, json.loads(geometry.ExportToJson())))
    dataset = None
    check(raw_features, 'Source shapefile contains no features')
    features = []
    for object_id, (key, stable_key, attrs, geometry) in enumerate(
            sorted(raw_features, key=lambda row: row[0].casefold()), 1):
        attrs['OBJECTID'] = object_id
        attrs['GlobalID'] = str(uuid.uuid5(uuid.NAMESPACE_URL, c['source_url']+'#'+stable_key))
        features.append(dict(type='Feature', id=object_id, properties=attrs, geometry=geometry))
    save(dest/'source.geojson', dict(type='FeatureCollection', features=features), False)
    save(dest/'metadata.json', dict(source=c['source_url'], download_url=c['download_url'],
                                    archive_shapefile=shapefiles[0],
                                    coordinate_system='OGC:CRS84'))
    return features


def extract_geospatial_zip(c, dest):
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp)/'source.zip'
        subprocess.run(['curl', '-fsSL', '--retry', '3', '--max-time', '120',
                        '--output', str(archive), c['download_url']], check=True)
        return read_geospatial_zip(c, archive, dest)


def normalize(features,c):
    missing,repairs,rows = [],[],[]
    for f in features:
        attrs = f['properties'].copy()
        oid = attrs['OBJECTID']
        check(f['geometry'] and f['geometry']['type'] in ('Polygon','MultiPolygon'), f'Missing polygon {oid}')
        g = ogr.CreateGeometryFromJson(json.dumps(f['geometry']))
        if not g.IsValid():
            area = g.GetArea()
            g = g.MakeValid()
            check(g.GetGeometryName() in ('POLYGON','MULTIPOLYGON') and g.IsValid(),f'Unusable repair {oid}')
            # This is a relative-change guard in the returned CRS, not a legal area calculation.
            delta = abs(g.GetArea()-area)/area if area>0 else 1
            check(delta <= 0.0001, f'Area change requires review for {oid}')
            repairs.append(dict(OBJECTID=oid,relative_area_change=delta))
        check(not g.IsEmpty() and g.GetArea()>0, f'Empty geometry {oid}')
        x1,x2,y1,y2=g.GetEnvelope()
        check(-89<x1<x2<-86 and 41<y1<y2<43, f'Unexpected coordinates {oid}')
        if not str(attrs.get(c['label']) or '').strip():
            missing.append(oid)
        rows.append((attrs,g))
    gids = [a['GlobalID'] for a,g in rows]
    check(all(gids) and len(set(gids))==len(rows), 'Missing or duplicate GlobalID')
    return rows,dict(missing_label_ids=missing,geometry_repairs=repairs)


def write_parquet(rows,path):
    types={'POLYGON':'Polygon','MULTIPOLYGON':'MultiPolygon'}
    kinds=sorted({types[g.GetGeometryName()] for _,g in rows})
    metadata={'version':'1.1.0','primary_column':'geometry',
              'columns':{'geometry':{'encoding':'WKB','geometry_types':kinds}}}
    # Omitted CRS in GeoParquet means longitude, latitude in OGC:CRS84.
    table=pa.Table.from_pylist([dict(a,geometry=bytes(g.ExportToWkb())) for a,g in rows])
    table=table.replace_schema_metadata({b'geo':json.dumps(metadata).encode()})
    pq.write_table(table,path,compression='zstd')


def write_tiles(c,geo,path):
    # Reduce dense municipal outlines at overview zooms, keeping full precision at max zoom.
    options = (['-dsco','SIMPLIFICATION='+str(c['simplification']),
                '-dsco','SIMPLIFICATION_MAX_ZOOM=0'] if 'simplification' in c else [])
    subprocess.run(['ogr2ogr','--config','GDAL_NUM_THREADS','1','-f','PMTiles',str(path),
                    str(geo),'-nln',c['id'],'-dsco','MINZOOM='+str(c['minzoom']),
                    '-dsco','MAXZOOM='+str(c['maxzoom']),'-dsco','EXTENT='+str(c.get('extent',4096)),
                    '-dsco','BUFFER='+str(c.get('extent',4096)//64),'-dsco','MAX_SIZE=3000000',*options],check=True)


def readback(c,folder,ids):
    report={}
    if (folder/'data.parquet').exists():
        tab=pq.read_table(folder/'data.parquet')
        check(json.loads(tab.schema.metadata[b'geo'])['primary_column']=='geometry','GeoParquet metadata')
        reconcile(ids,tab.column('OBJECTID').to_pylist())
        check(all(ogr.CreateGeometryFromWkb(v).IsValid() for v in tab['geometry'].to_pylist()),'Invalid WKB')
    if (folder/'data.geojson').exists():
        feats=json.loads((folder/'data.geojson').read_text())['features']
        reconcile(ids,[f['properties']['OBJECTID'] for f in feats])
        check(all(ogr.CreateGeometryFromJson(json.dumps(f['geometry'])).IsValid() for f in feats),'Invalid GeoJSON')
    if (folder/'data.pmtiles').exists():
        expected=set(ids)
        for z in range(c['minzoom'],c['maxzoom']+1):
            ds=gdal.OpenEx(str(folder/'data.pmtiles'),gdal.OF_VECTOR,
                           open_options=[f'ZOOM_LEVEL={z}','CLIP=NO'])
            found={f['OBJECTID'] for f in ds.GetLayerByName(c['id'])}
            check(found <= expected, 'Unexpected tile IDs')
            report[str(z)]=len(found)
            if z==c['maxzoom']:
                reconcile(ids,list(found))
            ds=None
    return report


def write_style(c,dest):
    name=c['id']
    style={'id':name,'source':name,'source-layer':name}
    save(dest/'style.json',{'source':{'type':'vector','url':'pmtiles://data.pmtiles','promoteId':'GlobalID'},
        'layers':[dict(style,id=name+'_fill',type='fill',paint={'fill-color':c['color'],'fill-opacity':0.13}),
                  dict(style,id=name+'_line',type='line',paint={'line-color':c['color'],'line-width':1.7})]})


def build_layer(c,root,formats):
    print('Building',c['id'],flush=True)
    dest=root/c['category']/c['id']
    dest.mkdir(parents=True)
    features=extract(c,dest)
    captured=utc()
    rows,issues=normalize(features,c)
    save(dest/'exceptions.json',issues)
    geo=dest/'data.geojson'
    if 'geojson' in formats or 'pmtiles' in formats:
        save(geo,dict(type='FeatureCollection',features=[
            dict(type='Feature',properties=a,geometry=json.loads(g.ExportToJson())) for a,g in rows]),False)
    if 'geoparquet' in formats:
        write_parquet(rows,dest/'data.parquet')
    if 'pmtiles' in formats:
        write_tiles(c,geo,dest/'data.pmtiles')
        write_style(c,dest)
    if 'geojson' not in formats:
        geo.unlink(missing_ok=True)
    counts=readback(c,dest,[a['OBJECTID'] for a,g in rows])
    report=dict(c,source=c.get('source_url', SERVICE+'/'+str(c.get('layer'))),
                retrieved_utc=captured,effective_date=None,
                source_sha256=digest(dest/'source.geojson'),feature_count=len(rows),
                missing_labels=len(issues['missing_label_ids']),repairs=len(issues['geometry_repairs']),
                unique_ids_per_zoom=counts,path=dest.relative_to(root).as_posix()+'/',
                formats={k:FORMATS[k] for k in formats},key='GlobalID')
    save(dest/'manifest.json',report)
    print(c['id'],len(rows),'features, tile coverage',counts,flush=True)
    return report


def inventory(selected=LAYERS):
    county_layers=[c for c in selected if c.get('source_type', 'arcgis') == 'arcgis']
    data=fetch(SERVICE) if county_layers else {'layers':[]}
    configured={c['layer']:c['id'] for c in LAYERS if 'layer' in c}
    return dict(service=SERVICE, retrieved_utc=utc(), layers=[
        dict(layer=x['id'],name=x['name'],configured=configured.get(x['id']))
        for x in data['layers']],
        additional_sources=[dict(id=c['id'],name=c['name'],source=c['source_url'])
                            for c in selected if c.get('source_type')])


def validate(root):
    expected={}
    for line in (root/'SHA256SUMS').read_text().splitlines():
        h,name=line.split('  ',1)
        expected[name]=h
    actual={p.relative_to(root).as_posix():digest(p) for p in root.rglob('*')
            if p.is_file() and p!=root/'SHA256SUMS'}
    check(actual==expected,'Checksum or file list mismatch')
    catalog=json.loads((root/'catalog.json').read_text())
    for c in catalog['layers']:
        folder=(root/c['path']).resolve()
        check(folder.is_relative_to(root.resolve()),'Invalid layer path')
        check(json.loads((folder/'manifest.json').read_text())==c,'Manifest mismatch')
        source=folder/'source.geojson'
        check(digest(source)==c['source_sha256'],'Source mismatch')
        ids=[f['properties']['OBJECTID'] for f in json.loads(source.read_text())['features']]
        check(len(set(ids))==len(ids)==c['feature_count'],'Wrong source count')
        check(all((folder/FORMATS[k]).is_file() for k in c['formats']),'Missing format')
        check(readback(c,folder,ids)==c['unique_ids_per_zoom'],'Inconsistent zoom report')
    return catalog


def compare(oldroot,old,newroot,new):
    def index(root,c):
        data=json.loads((root/c['path']/'source.geojson').read_text())
        return {f['properties']['GlobalID']:f for f in data['features']}
    prev={c['id']:c for c in old['layers']}
    changes={}
    for c in new['layers']:
        key=c['id']
        if key not in prev:
            changes[key]={'status':'no_baseline'}
            continue
        a,b=index(oldroot,prev[key]),index(newroot,c)
        changes[key]=dict(added=sorted(b.keys()-a.keys()),removed=sorted(a.keys()-b.keys()),
                          changed=sorted(k for k in a.keys() & b.keys() if a[k]!=b[k]))
    return changes


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument('--operation',choices=['build','inventory','validate','compare'],default='build')
    cli.add_argument('--selection',default='all')
    cli.add_argument('--format',choices=['all',*FORMATS],default='all')
    cli.add_argument('--previous',type=Path)
    cli.add_argument('--output',type=Path,default=Path('out/gis-layers'))
    args=cli.parse_args()
    baseline=validate(args.previous) if args.previous else None
    if args.operation=='validate':
        print('Verified',len((baseline or validate(args.output))['layers']),'layers')
        return
    if args.operation=='compare' and not baseline:
        cli.error('Supply --previous with a validated prior build')
    if args.output.exists():
        cli.error('Output already exists. Choose a fresh --output directory.')
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent.resolve()) as tmp:
        dest=Path(tmp)/'gis-layers'
        dest.mkdir()
        chosen=select(args.selection) if args.operation!='inventory' else LAYERS
        service=inventory(chosen)
        save(dest/'inventory.json',service)
        if args.operation!='inventory':
            formats=list(FORMATS) if args.format=='all' else [args.format]
            reports=[build_layer(c,dest,formats) for c in chosen]
            catalog=dict(schema_version=1,created_utc=utc(),commit=os.getenv('GITHUB_SHA'),
                         selection=args.selection,partial=len(chosen)!=len(LAYERS) or args.format!='all',
                         gdal=gdal.VersionInfo('RELEASE_NAME'),pyarrow=pa.__version__,layers=reports)
            save(dest/'catalog.json',catalog)
            if 'pmtiles' in formats:
                shutil.copytree(ROOT/'preview',dest/'preview')
            if baseline:
                save(dest/'changes.json',compare(args.previous,baseline,dest,catalog))
        files=sorted(p for p in dest.rglob('*') if p.is_file())
        (dest/'SHA256SUMS').write_text(''.join(f'{digest(p)}  {p.relative_to(dest).as_posix()}\n' for p in files))
        if args.operation!='inventory':
            validate(dest)
        dest.rename(args.output)
        print('Published',args.output,flush=True)


if __name__=='__main__':
    main()
