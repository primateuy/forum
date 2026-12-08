from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestForumJournalNameFormat(TransactionCase):
    """Se corre sobre la base del cliente: usa la compania y el plan contable
    que ya existen en vez de armar uno de cero."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.cuentas = cls.env["account.account"].search(
            [("company_id", "=", cls.company.id), ("deprecated", "=", False)], limit=2
        )
        cls.journal = cls.env["account.journal"].create(
            {
                "name": "PDV Cierres (test)",
                "code": "TPDV",
                "type": "general",
                "company_id": cls.company.id,
            }
        )

    def setUp(self):
        super().setUp()
        if len(self.cuentas) < 2:
            self.skipTest("La compania no tiene plan contable cargado")

    def _asiento(self, date="2026-12-15", name=None, post=False):
        vals = {
            "journal_id": self.journal.id,
            "date": date,
            "line_ids": [
                (0, 0, {"account_id": self.cuentas[0].id, "debit": 10, "credit": 0, "name": "d"}),
                (0, 0, {"account_id": self.cuentas[1].id, "debit": 0, "credit": 10, "name": "c"}),
            ],
        }
        if name:
            vals["name"] = name
        move = self.env["account.move"].create(vals)
        if post:
            move._post(soft=False)
        return move

    def _exigir_formato(self, desde="2026-12-01"):
        self.journal.write(
            {
                "forum_move_name_regex": r"^TPDV/\d{4}/\d{2}/\d{4}$",
                "forum_move_name_date_from": desde,
                "forum_move_name_example": "TPDV/2026/12/0001",
            }
        )

    def test_numeracion_automatica_no_se_bloquea(self):
        """El flujo normal sigue funcionando: Odoo numera solo y el formato que
        genera cumple la validacion. Es el caso que rompia sequence_override_regex."""
        self._exigir_formato()
        primero = self._asiento(post=True)
        self.assertEqual(primero.name, "TPDV/2026/12/0001")
        segundo = self._asiento(date="2026-12-16", post=True)
        self.assertEqual(segundo.name, "TPDV/2026/12/0002")

    def test_numero_tipeado_a_mano_se_rechaza(self):
        self._exigir_formato()
        with self.assertRaises(ValidationError):
            self._asiento(name="AJUSTE POR REDONDEO")

    def test_numero_tipeado_en_borrador_tambien_se_rechaza(self):
        """Un asiento en borrador con el numero tipeado ya secuestra la
        numeracion: _get_last_sequence_domain filtra por name != '/' pero no
        por estado."""
        self._exigir_formato()
        with self.assertRaises(ValidationError):
            self._asiento(name="B-3719922-214765780014", post=False)

    def test_asiento_anterior_al_corte_no_se_valida(self):
        """La historia sucia del diario queda intacta."""
        self._exigir_formato(desde="2026-12-01")
        move = self._asiento(date="2026-11-20", name="AJUSTE POR REDONDEO4414")
        self.assertEqual(move.name, "AJUSTE POR REDONDEO4414")

    def test_sin_fecha_de_corte_se_valida_todo(self):
        self.journal.write(
            {
                "forum_move_name_regex": r"^TPDV/\d{4}/\d{2}/\d{4}$",
                "forum_move_name_date_from": False,
            }
        )
        with self.assertRaises(ValidationError):
            self._asiento(date="2020-01-01", name="CUALQUIER COSA")

    def test_diario_sin_formato_no_valida_nada(self):
        move = self._asiento(name="CUALQUIER COSA")
        self.assertEqual(move.name, "CUALQUIER COSA")

    def test_renombrar_el_primero_del_periodo_sigue_siendo_posible(self):
        """El arreglo manual (poner el formato bueno en el primer asiento del
        periodo) no puede quedar bloqueado por el propio constraint."""
        move = self._asiento(date="2026-12-01", post=True)
        self._exigir_formato()
        move.name = "TPDV/2026/12/0001"
        self.assertEqual(move.name, "TPDV/2026/12/0001")

    def test_regex_invalida_se_rechaza(self):
        with self.assertRaises(ValidationError):
            self.journal.forum_move_name_regex = r"^TPDV/(\d{4}$"

    def test_aviso_al_configurar_sobre_un_diario_sucio(self):
        """Al configurar el formato, el diario avisa que hay asientos en
        infraccion desde la fecha de corte."""
        self._asiento(date="2026-12-05", name="AJUSTE POR REDONDEO9999", post=True)
        self.journal.invalidate_recordset()
        form = self.journal
        form.forum_move_name_regex = r"^TPDV/\d{4}/\d{2}/\d{4}$"
        form.forum_move_name_date_from = "2026-12-01"
        aviso = form._onchange_forum_move_name_regex()
        self.assertTrue(aviso and aviso.get("warning"))
        self.assertIn("AJUSTE POR REDONDEO9999", aviso["warning"]["message"])
