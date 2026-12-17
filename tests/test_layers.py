import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import shutil
from unittest.mock import patch
from osgeo import gdal, ogr, osr
from layers import (
    normalize, reconcile, select, validate, save, compare, digest, write_parquet,
    readback, read_socrata_geojson, extract_socrata_geojson, inventory, build_layer,
)


class LayerTests(unittest.TestCase):
    def test_selection(self):
        self.assertEqual({x['id'] for x in select('administrative')},
                         {'political_township','municipality'})
        self.assertEqual([x['id'] for x in select('neighborhoods')],
                         ['chicago_neighborhoods'])
        with self.assertRaises(ValueError):
            select('unknown')

    def test_neighborhood_inventory_does_not_depend_on_county_service(self):
        with patch('layers.fetch', side_effect=AssertionError('unexpected network request')):
            result=inventory(select('neighborhoods'))
        self.assertEqual(result['layers'],[])
        self.assertEqual(result['additional_sources'][0]['id'],'chicago_neighborhoods')

    def test_neighborhood_download_requests_tabular_geojson(self):
        config=select('chicago_neighborhoods')[0]
        url=urlparse(config['download_url'])
        self.assertEqual(url.path, '/resource/y6yq-dbs2.geojson')
        self.assertEqual(parse_qs(url.query), {'$limit':['50000']})

    def test_missing_or_repeated_object(self):
        reconcile([1,2],[2,1])
        for page in ([1],[1,1],[1,2,3]):
            with self.assertRaises(ValueError):
                reconcile([1,2],page)

    def test_attributes_and_missing_label(self):
        attrs={'OBJECTID':8,'GlobalID':'g','AGENCYNUM':'000125','NAME':None}
        ring=[[-88,42],[-87.99,42],[-87.99,41.99],[-88,42]]
        feature=dict(properties=attrs,geometry=dict(type='Polygon',coordinates=[ring]))
        rows,issues=normalize([feature],{'label':'NAME'})
        self.assertEqual(issues['missing_label_ids'],[8])
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            write_parquet(rows,folder/'data.parquet')
            readback({},folder,[8])
            import pyarrow.parquet as pq
            self.assertEqual(pq.read_table(folder/'data.parquet')['AGENCYNUM'][0].as_py(),'000125')
        with self.assertRaises(ValueError):
            normalize([feature,feature],{'label':'NAME'})

    def test_checksum_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            save(folder/'catalog.json',{'layers':[]})
            (folder/'SHA256SUMS').write_text(digest(folder/'catalog.json')+'  catalog.json\n')
            validate(folder)
            (folder/'catalog.json').write_text('tampered')
            with self.assertRaises(ValueError):
                validate(folder)

    def test_changes(self):
        catalog={'layers':[{'id':'test','path':'.'}]}
        with tempfile.TemporaryDirectory() as td:
            a,b=Path(td)/'old',Path(td)/'new'
            for root,ids in [(a,['a','b']),(b,['b','c'])]:
                root.mkdir()
                save(root/'source.geojson',{'features':[{'properties':{'GlobalID':k,'OBJECTID':i}}
                                                        for i,k in enumerate(ids)]})
            result=compare(a,catalog,b,catalog)
            self.assertEqual(result['test'],dict(added=['c'],removed=['a'],changed=['b']))

    def test_socrata_geojson_import_uses_repeatable_ids_and_wgs84(self):
        config={
            'id':'chicago_neighborhoods',
            'category':'neighborhoods',
            'name':'Chicago Neighborhoods (approximate)',
            'source_url':'https://example.test/neighborhoods',
            'download_url':'https://example.test/neighborhoods.geojson',
            'key_field':'pri_neigh',
            'fields':['pri_neigh','sec_neigh'],
            'label':'pri_neigh',
            'color':'#7a3e9d',
            'minzoom':8,
            'maxzoom':15,
        }
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            source=root/'shape'
            source.mkdir()
            shp=source/'neighborhoods.shp'
            driver=ogr.GetDriverByName('ESRI Shapefile')
            dataset=driver.CreateDataSource(str(shp))
            srs=osr.SpatialReference()
            srs.ImportFromEPSG(3857)
            layer=dataset.CreateLayer('neighborhoods',srs,ogr.wkbPolygon)
            wgs84=osr.SpatialReference()
            wgs84.ImportFromEPSG(4326)
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            project=osr.CoordinateTransformation(wgs84,srs)
            layer.CreateField(ogr.FieldDefn('pri_neigh',ogr.OFTString))
            layer.CreateField(ogr.FieldDefn('sec_neigh',ogr.OFTString))
            for name in ('Lake View','Albany Park'):
                ring=ogr.Geometry(ogr.wkbLinearRing)
                for x,y in [(-87.7,41.9),(-87.69,41.9),(-87.69,41.89),(-87.7,41.9)]:
                    projected=project.TransformPoint(x,y)
                    ring.AddPoint(projected[0],projected[1])
                polygon=ogr.Geometry(ogr.wkbPolygon)
                polygon.AddGeometry(ring)
                feature=ogr.Feature(layer.GetLayerDefn())
                feature.SetField('pri_neigh',name)
                feature.SetField('sec_neigh','')
                feature.SetGeometry(polygon)
                layer.CreateFeature(feature)
            dataset=None
            geojson=root/'source.geojson'
            translated=gdal.VectorTranslate(str(geojson),str(shp),format='GeoJSON',dstSRS='EPSG:4326')
            translated=None
            first_dir,second_dir=root/'first',root/'second'
            first_dir.mkdir()
            second_dir.mkdir()
            with patch('layers.subprocess.run',
                       side_effect=lambda args,check: shutil.copyfile(geojson,args[-2])) as download:
                first=extract_socrata_geojson(config,first_dir)
            self.assertEqual(download.call_args.args[0][-1],config['download_url'])
            second=read_socrata_geojson(config,geojson,second_dir)
            self.assertEqual([f['properties']['pri_neigh'] for f in first],
                             ['Albany Park','Lake View'])
            self.assertAlmostEqual(first[0]['geometry']['coordinates'][0][0][0],-87.7,places=4)
            self.assertAlmostEqual(first[0]['geometry']['coordinates'][0][0][1],41.9,places=4)
            self.assertEqual([f['properties']['GlobalID'] for f in first],
                             [f['properties']['GlobalID'] for f in second])
            self.assertEqual(len({f['properties']['GlobalID'] for f in first}),2)
            package=root/'package'
            with patch('layers.extract',
                       side_effect=lambda c,d: read_socrata_geojson(c,geojson,d)):
                report=build_layer(config,package,['geojson','geoparquet','pmtiles'])
            layer_dir=package/'neighborhoods'/'chicago_neighborhoods'
            self.assertEqual(report['feature_count'],2)
            self.assertEqual(report['unique_ids_per_zoom']['15'],2)
            self.assertTrue((layer_dir/'data.pmtiles').is_file())
            dataset=ogr.Open(str(shp),1)
            layer=dataset.GetLayer()
            feature=layer.GetFeature(0)
            feature.SetFieldNull('pri_neigh')
            layer.SetFeature(feature)
            feature=layer=None
            dataset=None
            geojson.unlink()
            translated=gdal.VectorTranslate(str(geojson),str(shp),format='GeoJSON',dstSRS='EPSG:4326')
            translated=None
            with self.assertRaisesRegex(ValueError,'Missing or invalid stable source key'):
                read_socrata_geojson(config,geojson,first_dir)
