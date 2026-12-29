"""Offline regression tests for interrupted MBTiles updates."""

from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import ostools


class UpdateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / 'map.mbtiles'
        self.output = Path(directory.name) / 'map_2025-01.mbtiles'
        with closing(sqlite3.connect(self.source)) as db:
            db.execute('CREATE TABLE metadata (name text, value text)')
            db.executemany('INSERT INTO metadata VALUES (?, ?)', [
                ('name', 'Map 2024/01'), ('format', 'webp'), ('bounds', '1,2,3,4')
            ])
            db.execute('CREATE TABLE tiles (zoom_level, tile_column, tile_row, tile_data)')
            db.executemany('INSERT INTO tiles VALUES (?, ?, ?, ?)', [
                (16, 1, 4, b'old'), (16, 1, 4, b'old'), (16, 2, 4, b'old')
            ])
            db.commit()

        get = patch('ostools.requests.get')
        self.get = get.start()
        self.addCleanup(get.stop)
        sleep = patch('ostools.time.sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def update(self):
        return ostools.update(str(self.source), 1.5, '2025-01', False)

    def rows(self, table):
        with closing(sqlite3.connect(self.output)) as db:
            return db.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()

    def test_resume_after_network_error(self):
        self.get.side_effect = [Mock(content=b'first'), requests.ConnectionError()]
        with self.assertRaises(requests.ConnectionError):
            self.update()
        self.assertEqual(self.rows('tiles'), [(16, 1, 4, b'first')])
        failed_request = self.get.call_args

        self.get.reset_mock()
        self.sleep.reset_mock()
        self.get.side_effect = [Mock(content=b'second')]
        self.assertTrue(self.update())
        self.assertTrue(self.update())  # A complete output needs no requests.
        self.assertEqual(self.get.call_args_list, [failed_request])
        self.sleep.assert_called_once_with(1.5)
        self.assertEqual(self.rows('tiles'), [(16, 1, 4, b'first'), (16, 2, 4, b'second')])
        self.assertEqual(self.rows('metadata'), [
            ('bounds', '1,2,3,4'), ('format', 'png'), ('name', 'Map 2025/01')
        ])

    def test_resume_at_a_different_zoom_level(self):
        self.get.return_value = Mock(content=b'level 16')
        self.assertTrue(self.update())
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO tiles VALUES (15, 1, 4, ?)", (b'old',))
            db.commit()

        self.get.side_effect = requests.ConnectionError()
        with self.assertRaises(requests.ConnectionError):
            self.update()
        self.get.reset_mock()
        self.get.side_effect = [Mock(content=b'level 15')]
        self.assertTrue(self.update())
        self.get.assert_called_once()
        self.assertTrue(self.get.call_args[0][0].endswith('/15/1/32763.png'))
        self.assertEqual(self.rows('tiles')[0], (15, 1, 4, b'level 15'))

    def test_http_errors_do_not_count_as_downloads(self):
        response = Mock(content=b'error page')
        response.raise_for_status.side_effect = requests.HTTPError()
        self.get.return_value = response
        with self.assertRaises(requests.HTTPError):
            self.update()
        self.assertEqual(self.rows('tiles'), [])
        self.get.return_value = Mock(content=b'ok')
        self.assertTrue(self.update())
        self.assertEqual(self.get.call_count, 3)

    def test_resume_when_only_empty_metadata_table_survived(self):
        # Older versions could leave the first CREATE TABLE committed on its own.
        with closing(sqlite3.connect(self.output)) as db:
            db.execute('CREATE TABLE metadata (name text, value text)')
        self.get.return_value = Mock(content=b'ok')
        self.assertTrue(self.update())
        self.assertEqual(len(self.rows('metadata')), 3)
        self.assertEqual(len(self.rows('tiles')), 2)

    def test_empty_response_can_be_retried(self):
        self.get.return_value = Mock(content=b'')
        with self.assertRaises(ValueError):
            self.update()
        self.assertEqual(self.rows('tiles'), [])
        self.get.return_value = Mock(content=b'ok')
        self.assertTrue(self.update())
        self.assertEqual(len(self.rows('tiles')), 2)

    def test_mismatched_output_is_left_alone(self):
        self.get.return_value = Mock(content=b'ok')
        self.update()
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE metadata SET value = 'Other 2024/01' WHERE name = 'name'")
            db.commit()
        self.get.reset_mock()
        with self.assertRaises(ValueError):
            self.update()
        self.get.assert_not_called()
        self.assertIn(('name', 'Map 2025/01'), self.rows('metadata'))
        self.assertEqual(len(self.rows('tiles')), 2)

    def test_cli_confirmation_and_resume(self):
        command = ['update', str(self.source), '-container', '2025-01']
        with patch('sys.argv', ['ostools.py'] + command), patch('builtins.input', return_value='N'):
            runpy.run_path(ostools.__file__, run_name='__main__')
        self.get.assert_not_called()
        self.assertFalse(self.output.exists())

        self.get.side_effect = [Mock(content=b'first'), KeyboardInterrupt(), Mock(content=b'second')]
        with patch('sys.argv', ['ostools.py', '--yes'] + command), patch('builtins.input') as prompt:
            with self.assertRaises(KeyboardInterrupt):
                runpy.run_path(ostools.__file__, run_name='__main__')
            runpy.run_path(ostools.__file__, run_name='__main__')
        prompt.assert_not_called()
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.rows('tiles'), [(16, 1, 4, b'first'), (16, 2, 4, b'second')])


if __name__ == '__main__':
    unittest.main()
