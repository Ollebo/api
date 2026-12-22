"""External (customer mapserver) maps in listings and search.

The clause tests always run. The query tests need the docker-compose database
seeded from db/init.sql (POSTGRES_* env vars) and skip without it:

    cd code && python -m unittest test_external_maps
"""
import unittest

from db import postgis

SPACE = '22222222-2222-2222-2222-222222222222'
OTHER = '11111111-1111-1111-1111-111111111111'
EXTERNAL = 'cccccccc-cccc-cccc-cccc-cccccccccccc'


class VisibilityClause(unittest.TestCase):
    def test_access_is_not_part_of_visibility(self):
        for groups in (None, [], [SPACE]):
            sql, params = postgis._visibility_clause(groups)
            self.assertNotIn('access', sql)
            self.assertIn('publish_status', sql)
            self.assertEqual(params[0], 'public')

    def test_outsider_row_without_public_render_is_dropped(self):
        row = {'space_id': SPACE, 'publish_status': 'private',
               'access': 'public', 'source': 'external',
               'tilesurl': 'https://demo1.ms.ollebo.com/x'}
        self.assertEqual(postgis.public_map_view([dict(row)], [OTHER]), [])
        self.assertEqual(len(postgis.public_map_view([dict(row)], [SPACE])), 1)


def _database_ready():
    try:
        postgis.healthcheck()
        return postgis.getMapScoped(EXTERNAL, [SPACE]) is not None
    except Exception:
        return False


class ExternalMapsInQueries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _database_ready():
            raise unittest.SkipTest('no database seeded from db/init.sql')

    def _all(self, groups):
        v2 = postgis.search_v2.parse_search({})
        return {
            'list': postgis.getDataDb('maps', groups=groups),
            'search': postgis.searchMaps({'tags': 'external'}, groups=groups),
            'v2': postgis.searchMapsV2(v2, groups=groups)['items'],
        }

    def test_member_sees_the_map_and_its_server(self):
        for name, rows in self._all([SPACE]).items():
            row = [r for r in rows if str(r['mapid']) == EXTERNAL]
            self.assertEqual(len(row), 1, name)
            self.assertEqual(row[0]['source'], 'external', name)
            self.assertEqual(row[0]['mapserver_hostname'],
                             'demo1.ms.ollebo.com', name)
            self.assertIsNotNone(row[0]['mapserver_online'], name)

    def test_outsiders_do_not(self):
        for groups in (None, [OTHER]):
            for name, rows in self._all(groups).items():
                self.assertNotIn(EXTERNAL, [str(r['mapid']) for r in rows], name)
            self.assertIsNone(postgis.getMapScoped(EXTERNAL, groups))


if __name__ == '__main__':
    unittest.main()
