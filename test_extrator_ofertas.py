import os
import tempfile
import unittest
from pathlib import Path

from ofertas.extrator_ofertas import carregar_curriculo


class CarregamentoDeCurriculoTests(unittest.TestCase):
    def test_curriculo_padrao_e_carregado_fora_da_raiz_do_repositorio(self):
        diretorio_original = Path.cwd()
        with tempfile.TemporaryDirectory() as diretorio_temporario:
            try:
                os.chdir(diretorio_temporario)
                curriculo = carregar_curriculo(None)
            finally:
                os.chdir(diretorio_original)

        self.assertEqual(curriculo["_meta"]["curso_codigo"], "85783")
        self.assertIn("ICP359", curriculo["disciplinas"])
        self.assertEqual(curriculo["alias_codigo"]["ICP101"], "ICP359")


if __name__ == "__main__":
    unittest.main()
