from datetime import date, datetime
from unittest.mock import patch

import psycopg2

from odoo.tests import tagged

from odoo.addons.pos_sale_order_sync.scripts import comun
from odoo.addons.pos_sale_order_sync.scripts import corregir_fecha_asientos as script

from .comun_scripts import ComunScripts, TransaccionTest, a_las


@tagged("post_install", "-at_install")
class TestScriptFechas(ComunScripts):
    """3859, parte C: el script de la fecha de los asientos."""

    PREFIJO = "FEC"
    principal = staticmethod(script.principal)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Una cotización distinta por día; el 5/11 queda sin cargar a propósito.
        cls.divisa = "secondary_currency_id" in cls.company._fields and cls.company.sudo().secondary_currency_id
        if cls.divisa:
            Tasa = cls.env["res.currency.rate"].sudo()
            dias = [date(2026, 10, 30), date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 5)]
            Tasa.search([("currency_id", "=", cls.divisa.id), ("name", "in", dias)]).unlink()
            Tasa.create([{"currency_id": cls.divisa.id, "company_id": cls.company.id, "name": d, "rate": 1 / (40 + i)}
                         for i, d in enumerate(dias[:-1])])

    def _corrido(self, venta_utc, producto=None, bien=False):
        """Asiento de una venta validada después, con el día en UTC, como los dejó la regularización."""
        entrega, _r = self._venta([(producto or self.product, 1)], venta_utc)
        fecha = entrega._franquicia_fecha_contable() if bien else venta_utc.date()
        self.assertFalse(entrega._franquicia_validar_entrega(fecha_contable=fecha))
        return entrega.move_ids.account_move_ids

    def _conciliar(self, asiento):
        """Contra otro asiento de la misma cuenta y con fecha anterior, como la factura."""
        linea = asiento.line_ids.filtered(lambda l: l.account_id.reconcile and l.debit)[:1]
        if not linea:
            linea = asiento.line_ids.filtered("debit")[:1]
            linea.account_id.reconcile = True
        contra = self.env["account.move"].create({
            "journal_id": asiento.journal_id.id, "date": date(2026, 10, 30), "line_ids": [
                (0, 0, {"account_id": linea.account_id.id, "credit": linea.debit, "partner_id": linea.partner_id.id}),
                (0, 0, {"account_id": asiento.line_ids.filtered("credit")[:1].account_id.id, "debit": linea.debit}),
            ]})
        contra.action_post()
        (linea | contra.line_ids.filtered("credit")).reconcile()
        self.assertTrue(linea.matching_number)
        return linea

    def _commit(self, corrida, esperados, **opciones):
        return self.correr("commit", **{"corrida": corrida, "tienda": self.warehouse.id, "tope": 500,
                                        "esperados": esperados, "margen": 0, **opciones})

    # --- Qué toma ---

    def test_informe_y_consulta_de_conteo_coinciden(self):
        self._conciliar(self._corrido(datetime(2026, 11, 3, 1, 0)))
        self._corrido(datetime(2026, 11, 3, 2, 0))
        self._corrido(datetime(2026, 11, 1, 1, 0))  # 31/10: cambia de mes
        self._corrido(datetime(2026, 11, 3, 1, 0), bien=True)
        self._corrido(datetime(2026, 11, 3, 18, 0))  # de tarde: el día es el mismo en UTC
        al_vender, _r = self._venta([(self.product, 1)], datetime(2026, 11, 3, 1, 0))
        al_vender._franquicia_validar_entrega(fecha_contable=date(2026, 11, 3))
        al_vender.date_done = datetime(2026, 11, 3, 1, 0, 5)
        self.env.flush_all()
        self.correr("informe", tienda=self.warehouse.id)
        filas = [f for f in comun.filas_sql(self.env, comun.leer_sql("asientos_corridos_conteo.sql"))
                 if f["tienda_id"] == self.warehouse.id]
        self.assertEqual([(f["corrida"], f["asientos"], f["conciliados"]) for f in filas], [("dia", 2, 1), ("mes", 1, 0)])
        lista = self.csv("informe_lista")
        self.assertEqual([f["corrida"] for f in lista], ["mes", "dia", "dia"])
        if self.divisa:
            self.assertRegex(self.texto, r"mes +2026-10 +0\.00 +2\.44 +2\.44")  # 100 / 41
            self.assertRegex(self.texto, r"mes +2026-11 +2\.38 +0\.00 +-2\.38")  # 100 / 42

    def test_sin_cotizacion_no_se_toca(self):
        if not self.divisa:
            self.skipTest("sin moneda secundaria")
        asiento = self._corrido(datetime(2026, 11, 6, 1, 0))  # del 5/11, sin cotización
        self.assertEqual(self._commit("dia", 1), {"no se toca": 1})
        self.assertEqual(asiento.date, date(2026, 11, 6))
        self.assertIn("no hay cotización cargada del 2026-11-05", self.csv("resultado")[0]["detalle"])

    # --- Las dos corridas ---

    def test_dia_conserva_numero_y_conciliacion(self):
        conciliado, suelto = self._corrido(datetime(2026, 11, 3, 1, 0)), self._corrido(datetime(2026, 11, 3, 2, 0))
        otro_mes = self._corrido(datetime(2026, 11, 1, 1, 0))
        bien = self._corrido(datetime(2026, 11, 3, 1, 0), bien=True)
        linea = self._conciliar(conciliado)
        numeros, conciliacion = (conciliado | suelto).mapped("name"), linea.matching_number
        capas = conciliado.stock_valuation_layer_ids.read(["create_date", "value", "quantity"])
        movimiento = conciliado.stock_move_id.date
        self.assertEqual(self._commit("dia", 2), {"guardada": 2})
        self.assertEqual((conciliado | suelto).mapped("date"), [date(2026, 11, 2)] * 2)
        self.assertEqual((conciliado | suelto).mapped("name"), numeros)
        self.assertEqual((linea.matching_number, conciliado.state), (conciliacion, "posted"))
        self.assertEqual(linea.matched_credit_ids.max_date, date(2026, 11, 2))
        self.assertEqual((otro_mes.date, bien.date), (date(2026, 11, 1), date(2026, 11, 2)))
        self.assertEqual(conciliado.stock_valuation_layer_ids.read(["create_date", "value", "quantity"]), capas)
        self.assertEqual(conciliado.stock_move_id.date, movimiento)
        if self.divisa:
            self.assertEqual(suelto.line_ids.filtered("debit").amount_secondary, 2.33)  # 100 / 43
        self.assertEqual(self._commit("dia", 0), {})

    def test_mes_toma_numero_nuevo_y_no_mezcla(self):
        asiento, del_dia = self._corrido(datetime(2026, 11, 1, 1, 0)), self._corrido(datetime(2026, 11, 3, 1, 0))
        linea = self._conciliar(asiento)
        viejo, conciliacion = asiento.name, linea.matching_number
        self.assertIn("/2026/11/", viejo)
        self.assertEqual(self._commit("mes", 1), {"guardada": 1})
        self.assertEqual((asiento.date, asiento.state), (date(2026, 10, 31), "posted"))
        self.assertIn("/2026/10/", asiento.name)
        self.assertEqual((linea.move_name, linea.matching_number), (asiento.name, conciliacion))
        self.assertEqual(del_dia.date, date(2026, 11, 3))
        self.assertFalse(self.env["account.move"].search([("name", "=", viejo), ("journal_id", "=", asiento.journal_id.id)]))
        self.assertEqual([f["resultado"] for f in self.csv("resultado")], ["por guardar", "guardada"])
        fila = self.csv("resultado")[0]
        self.assertEqual((fila["asiento_anterior"], fila["asiento_nuevo"]), (viejo, asiento.name))

    def test_prueba_deshace(self):
        asiento = self._corrido(datetime(2026, 11, 1, 1, 0))
        nombre = asiento.name
        cuenta = self.correr("prueba", corrida="mes", tienda=self.warehouse.id, tope=5)
        self.assertEqual(cuenta, {"probada": 1})
        self.assertEqual((asiento.date, asiento.name), (date(2026, 11, 1), nombre))

    # --- Si algo no da, se deshace ---

    def test_deshace_si_cambia_otra_columna_y_guarda_las_demas(self):
        malo, bueno = self._corrido(datetime(2026, 11, 3, 1, 0)), self._corrido(datetime(2026, 11, 3, 2, 0))
        original = script.escribir_fechas

        def escribir(env, asientos, corrida):
            original(env, asientos, corrida)
            env["account.move"].browse([a.id for a in asientos if a.id == malo.id]).write({"narration": "otra cosa"})

        with patch.object(script, "escribir_fechas", escribir):
            self.assertEqual(self._commit("dia", 2), {"deshecha": 1, "guardada": 1})
        self.assertEqual((malo.date, bueno.date), (date(2026, 11, 3), date(2026, 11, 2)))
        detalle = {f["resultado"]: f["detalle"] for f in self.csv("resultado")}["deshecha"]
        self.assertIn(f"cambió account_move {malo.id}: narration", detalle)

    def test_saltea_lo_que_otro_cambio_en_el_medio(self):
        uno, dos = self._corrido(datetime(2026, 11, 3, 1, 0)), self._corrido(datetime(2026, 11, 3, 2, 0))
        vueltas = []

        def ahora():
            vueltas.append(1)
            if len(vueltas) == 2:  # ya armado el plan
                uno.date = date(2026, 11, 2)
            return a_las(22, 45)()

        self.assertEqual(self._commit("dia", 2, ahora=ahora), {"salteada": 1, "guardada": 1})
        self.assertEqual(dos.date, date(2026, 11, 2))

    def test_corte_por_horario_entre_tandas_y_se_retoma(self):
        asientos = self._corrido(datetime(2026, 11, 3, 1, 0)) | self._corrido(datetime(2026, 11, 3, 2, 0))
        horas = iter([a_las(23, 19)()] * 2)
        cuenta = self._commit("dia", 2, tanda=1, ahora=lambda: next(horas, a_las(23, 20)()))
        self.assertEqual(cuenta, {"guardada": 1, "no alcanzada": 1})
        self.assertEqual(asientos.mapped("date"), [date(2026, 11, 2), date(2026, 11, 3)])
        self.assertEqual(self._commit("dia", 1), {"guardada": 1})
        self.assertEqual(asientos.mapped("date"), [date(2026, 11, 2)] * 2)

    def test_corte_justo_al_guardar(self):
        """El CSV dice lo mismo que la base, y la vuelta atrás mira la base."""
        casos = (
            ((None, KeyboardInterrupt()), True, date(2026, 11, 2), "guardada", {"guardada": 1}),
            ((KeyboardInterrupt(), None), True, date(2026, 11, 3), "deshecha", {"salteada": 1}),
            ((None, psycopg2.OperationalError("se cayó")), False, date(2026, 11, 2), "sin confirmar", {"guardada": 1}),
            ((psycopg2.OperationalError("se cayó"), None), False, date(2026, 11, 3), "sin confirmar", {"salteada": 1}),
        )
        for corte, contesta, queda, anotado, vuelta in casos:
            with self.subTest(corte=corte, contesta=contesta):
                asiento = self._corrido(datetime(2026, 11, 3, 1, 0))
                with patch.object(TransaccionTest, "al_guardar", corte), patch.object(TransaccionTest, "contesta", contesta), \
                        self.assertRaisesRegex(comun.Freno, ""):
                    self._commit("dia", 1)
                self.assertEqual(asiento.date, queda)
                self.assertEqual([f["resultado"] for f in self.csv("resultado")], ["por guardar", anotado])
                self.csv("antes")
                self.assertEqual(self._commit("dia", 1, volver=self.ruta), vuelta)
                asiento.date = date(2026, 11, 2)  # fuera del próximo caso

    # --- Frenos ---

    def test_frenos(self):
        asiento = self._corrido(datetime(2026, 11, 3, 1, 0))
        self.frena("modo desconocido", "aplicar")
        self.frena("exige FEC_CORRIDA, FEC_TIENDA, FEC_TOPE", "prueba")
        self.frena("exige FEC_ESPERADOS, FEC_MARGEN", "commit", corrida="dia", tienda=self.warehouse.id, tope=1)
        self.frena("corrida desconocida", "informe", corrida="todas")
        self.frena("de 1 a 100", "informe", tanda=101)
        with self.assertRaisesRegex(comun.Freno, "hay 1 y se esperaban 5"):
            self._commit("dia", 5)
        with self.assertRaisesRegex(comun.Freno, "de 22:30 a 23:20"):
            self._commit("dia", 1, ahora=a_las(23, 20))
        with comun.Candado(self.env), self.assertRaisesRegex(comun.Freno, "otra corrida"):
            self._commit("dia", 1)
        self.company.sudo().tax_lock_date = date(2026, 1, 31)
        with self.assertRaisesRegex(comun.Freno, "tax_lock_date = 2026-01-31"):
            self._commit("dia", 1)
        self.assertEqual(asiento.date, date(2026, 11, 3))

    def test_no_cambia_configuracion_ni_sale_nada(self):
        self._corrido(datetime(2026, 11, 3, 1, 0))
        self._corrido(datetime(2026, 11, 1, 1, 0))
        antes = comun.huella_configuracion(self.env)
        externos = comun.Externos(self.env, [])
        externos.marcar()
        self.correr("informe")
        self.correr("prueba", corrida="dia", tienda=self.warehouse.id, tope=5)
        self._commit("dia", 1)
        self._commit("mes", 1)
        self.assertEqual(comun.huella_configuracion(self.env), antes)
        self.assertEqual(externos.nuevos(), [])

    # --- Vuelta atrás ---

    def _foto(self, asientos):
        return {k: {c: v for c, v in fila.items() if c not in script.AUTORIA}
                for k, fila in script.foto(self.env, asientos.ids).items()}

    def test_volver_deja_todo_como_estaba(self):
        for corrida, ventas in (("dia", (datetime(2026, 11, 3, 1, 0), datetime(2026, 11, 3, 2, 0))),
                                ("mes", (datetime(2026, 11, 1, 1, 0), datetime(2026, 11, 1, 2, 0)))):
            with self.subTest(corrida=corrida):
                asientos = self._corrido(ventas[0]) | self._corrido(ventas[1], self.otro)
                self._conciliar(asientos[0])
                antes = self._foto(asientos)
                self._commit(corrida, 2)
                self.assertNotEqual(self._foto(asientos), antes)
                self.csv("antes")
                ruta = self.ruta
                self.assertEqual(self._commit(corrida, 2, volver=ruta), {"guardada": 2})
                self.assertEqual(self._foto(asientos), antes)
                self.assertEqual(self._commit(corrida, 2, volver=ruta), {"salteada": 2})

    def test_volver_no_pisa_un_numero_ya_tomado(self):
        asiento = self._corrido(datetime(2026, 11, 1, 1, 0))
        viejo = asiento.name
        self._commit("mes", 1)
        self.csv("antes")
        otro = self._corrido(datetime(2026, 11, 3, 18, 0))
        otro.name = viejo
        self.assertEqual(self._commit("mes", 1, volver=self.ruta), {"salteada": 1})
        self.assertIn("ya lo tomó otro asiento", self.csv("resultado")[0]["detalle"])
        self.assertEqual(asiento.date, date(2026, 10, 31))
