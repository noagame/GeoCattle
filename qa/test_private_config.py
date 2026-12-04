"""Configuración privada: lectura única del archivo .env y URL de base escapada."""
import tempfile
import unittest
from pathlib import Path

from adapters import private_config


class PrivateConfigTest(unittest.TestCase):
    def test_reads_bom_comments_spaces_and_quotes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env.qa'
            path.write_bytes('﻿APP_ENV=development\n# comentario\n\n  KEY = " con espacios "\nA="x=y"\nB=\'z\'\nC="sin cierre\n'.encode('utf-8'))
            self.assertEqual(private_config.read(path), {
                'APP_ENV': 'development', 'KEY': ' con espacios ', 'A': 'x=y', 'B': 'z', 'C': '"sin cierre'})

    def test_database_url_escapes_credentials(self):
        values = {'POSTGRES_USER': 'geo@cattle', 'POSTGRES_PASSWORD': 'p@ss/w:rd#1', 'DB_PORT': '55434',
                  'POSTGRES_DB': 'geocattle_academic'}
        self.assertEqual(private_config.database_url(values),
                         'postgresql+psycopg://geo%40cattle:p%40ss%2Fw%3Ard%231@127.0.0.1:55434/geocattle_academic')
        self.assertEqual(private_config.database_url(values, user='geocattle_app', password='x', host='database',
                                                     port=5432, database='tmp'),
                         'postgresql+psycopg://geocattle_app:x@database:5432/tmp')

    def test_each_launcher_has_its_own_file(self):
        self.assertEqual(private_config.config_file('development'), '.env.academic')
        self.assertEqual(private_config.config_file('development', docker=True), '.env.docker')
        self.assertEqual(private_config.config_file('production'), '.env.pilot')
        self.assertEqual(private_config.prototype_url('/api'), 'http://127.0.0.1:8084/api')


if __name__ == '__main__':
    unittest.main()
