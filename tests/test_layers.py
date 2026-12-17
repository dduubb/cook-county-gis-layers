import tempfile
import unittest
from pathlib import Path
from layers import normalize, reconcile, select, validate, save, compare, digest, write_parquet, readback


class LayerTests(unittest.TestCase):
    def test_selection(self):
        self.assertEqual({x['id'] for x in select('administrative')},
                         {'political_township','municipality'})
        with self.assertRaises(ValueError):
            select('unknown')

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
