import os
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
            dias = [date(2026, 10, 30), date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3),
                    date(2026, 11, 30), date(2026, 12, 1), date(2026, 11, 5)]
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
        self.assertEqual(self._commit("dia", 0), {"no se toca": 1})
        self.assertEqual(asiento.date, date(2026, 11, 6))
        self.assertIn("no hay cotización cargada del 2026-11-05", self.csv("resultado")[0]["detalle"])

    # --- Posible validación a mano ---

    def _a_mano(self, venta_utc):
        """Validado el mismo día que quedó en el asiento."""
        asiento = self._corrido(venta_utc)
        asiento.stock_move_id.picking_id.date_done = datetime.combine(asiento.date, datetime.min.time()).replace(hour=15)
        self.env.flush_all()
        return asiento

    def test_posible_manual_queda_afuera_sin_lista(self):
        comun_, a_mano = self._corrido(datetime(2026, 11, 3, 1, 0)), self._a_mano(datetime(2026, 11, 3, 1, 0))
        self.correr("informe", tienda=self.warehouse.id)
        self.assertRegex(self.texto, r"Tienda 3859 +dia +1 +0 +100\.00 +1 +100\.00 +0")
        self.assertIn(f"id {a_mano.id}, ", self.texto)
        (fila,) = [f for f in comun.filas_sql(self.env, comun.leer_sql("asientos_corridos_conteo.sql"))
                   if f["tienda_id"] == self.warehouse.id]
        self.assertEqual((fila["asientos"], fila["a_corregir"], fila["afuera_posible_manual"]), (2, 1, 1))
        self.assertEqual((float(fila["importe_a_corregir"]), float(fila["importe_afuera"])), (100, 100))
        self.assertEqual(self._commit("dia", 1), {"afuera": 1, "guardada": 1})
        self.assertIn("1 quedaron afuera por posible validación a mano", self.texto)
        self.assertNotIn("ATENCIÓN", self.texto)
        self.assertEqual((comun_.date, a_mano.date), (date(2026, 11, 2), date(2026, 11, 3)))

    def test_las_recepciones_corridas_se_cuentan_y_no_se_corrigen(self):
        entrega, recepcion = self._venta([(self.product, 1), (self.otro, -2)], datetime(2026, 11, 3, 1, 0))
        (entrega | recepcion)._franquicia_validar_entrega(fecha_contable=date(2026, 11, 3))
        self.env.flush_all()
        self.correr("informe", tienda=self.warehouse.id)
        self.assertIn("Recepciones de cliente con el asiento corrido: 1. No se corrigen", self.texto)
        self.assertRegex(self.texto, r"Tienda 3859 +1 +200\.00\n")
        filas = {f["corrida"]: f for f in comun.filas_sql(self.env, comun.leer_sql("asientos_corridos_conteo.sql"))
                 if f["tienda_id"] == self.warehouse.id}
        self.assertEqual({c: (f["asientos"], f["a_corregir"]) for c, f in filas.items()}, {"dia": (1, 1), "recepciones": (1, 0)})
        self.assertEqual(self._commit("dia", 1), {"guardada": 1})
        self.assertEqual(recepcion.move_ids.account_move_ids.date, date(2026, 11, 3))

    def test_posible_manual_se_incluye_por_lista_y_vuelve_sin_ella(self):
        self._corrido(datetime(2026, 11, 3, 1, 0))
        uno, dos = self._a_mano(datetime(2026, 11, 3, 1, 0)), self._a_mano(datetime(2026, 11, 3, 2, 0))
        with self.assertRaisesRegex(comun.Freno, "asientos a corregir: hay 2 y se esperaban 1"):
            self._commit("dia", 1, incluir=uno.id)
        self.assertEqual(self._commit("dia", 2, incluir=uno.id), {"afuera": 1, "guardada": 2})
        self.assertIn(f"Incluidos por lista: 1 ({uno.id})", self.texto)
        self.assertEqual((uno.date, dos.date), (date(2026, 11, 2), date(2026, 11, 3)))
        filas = {(f["asiento_id"], f["resultado"]): f["incluido_por_lista"] for f in self.csv("resultado")}
        self.assertEqual((filas[str(uno.id), "guardada"], filas[str(dos.id), "afuera"]), ("si", ""))
        self.assertEqual({f["asiento_id"]: f["incluido_por_lista"] for f in self.csv("antes")}[str(uno.id)], "si")
        ruta = self.ruta
        with self.assertRaisesRegex(comun.Freno, "no lleva FEC_INCLUIR"):
            self._commit("dia", 2, volver=ruta, incluir=uno.id)
        self.assertEqual(self._commit("dia", 2, volver=ruta), {"guardada": 2})
        self.assertEqual((uno.date, dos.date), (date(2026, 11, 3), date(2026, 11, 3)))

    def test_la_lista_frena_si_algun_id_no_corresponde(self):
        bueno, corriente = self._a_mano(datetime(2026, 11, 3, 1, 0)), self._corrido(datetime(2026, 11, 3, 1, 0))
        del_mes = self._a_mano(datetime(2026, 11, 1, 1, 0))
        sano = self._corrido(datetime(2026, 11, 3, 1, 0), bien=True)
        propia = self.warehouse
        self.warehouse = self.env["stock.warehouse"].create({"name": "Otra 3859", "code": "O3859", "company_id": self.company.id})
        ajeno = self._a_mano(datetime(2026, 11, 3, 1, 0))
        self.warehouse = propia
        for lista, motivo in (
            (f"{bueno.id},{sano.id}", f"{sano.id} no es un asiento corrido"),
            (f"{bueno.id},{corriente.id}", f"{corriente.id} no están marcados"),
            (f"{bueno.id},{ajeno.id}", f"{ajeno.id} es de Otra 3859"),
            (f"{del_mes.id}", f"{del_mes.id} es de Tienda 3859, corrida mes, y no de Tienda 3859, corrida dia"),
            (f"{bueno.id},{bueno.id}", f"repetidos: {bueno.id}"),
            (f"{bueno.id},todos", "«todos» no es un id"),
            (f"{bueno.id},", "«» no es un id"),
        ):
            with self.subTest(lista=lista), self.assertRaisesRegex(comun.Freno, motivo):
                self._commit("dia", 2, incluir=lista)
        self.frena("exige FEC_TIENDA y FEC_CORRIDA", "informe", incluir=bueno.id)
        self.assertEqual((bueno | corriente).mapped("date"), [date(2026, 11, 3)] * 2)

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
            ((KeyboardInterrupt(), None), True, date(2026, 11, 3), "deshecha", {}),
            ((None, psycopg2.OperationalError("se cayó")), False, date(2026, 11, 2), "sin confirmar", {"guardada": 1}),
            ((psycopg2.OperationalError("se cayó"), None), False, date(2026, 11, 3), "sin confirmar", {"no se toca": 1}),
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
                self.assertEqual(self._commit("dia", vuelta.get("guardada", 0), volver=self.ruta), vuelta)
                asiento.date = date(2026, 11, 2)  # fuera del próximo caso

    def test_la_vuelta_no_toca_lo_que_guardo_otra_corrida(self):
        """La primera muere antes de guardar; la segunda guarda los mismos. Volver la primera no hace nada."""
        for corrida, cuando in (("dia", datetime(2026, 11, 3, 1, 0)), ("mes", datetime(2026, 11, 1, 1, 0))):
            with self.subTest(corrida=corrida):
                asiento = self._corrido(cuando)
                with patch.object(TransaccionTest, "al_guardar", (psycopg2.OperationalError("se cayó"), None)), \
                        patch.object(TransaccionTest, "contesta", False), self.assertRaisesRegex(comun.Freno, ""):
                    self._commit(corrida, 1)
                self.csv("resultado")
                primera = self.ruta
                self.assertEqual(self._commit(corrida, 1), {"guardada": 1})
                queda = asiento.date, asiento.name
                self.assertEqual(self._commit(corrida, 0, volver=primera), {"no se toca": 1})
                self.assertIn("no lo guardó esa corrida: se cortó antes", self.texto)
                self.assertEqual((asiento.date, asiento.name), queda)
                # Si la base ya no recuerda la transacción, tampoco: se lista.
                with patch.object(TransaccionTest, "contesta", False):
                    self.assertEqual(self._commit(corrida, 0, volver=primera), {"no se toca": 1})
                self.assertIn("la base ya no recuerda esa transacción", self.texto)
                self.assertEqual((asiento.date, asiento.name), queda)

    def test_la_vuelta_exige_los_dos_archivos(self):
        self._corrido(datetime(2026, 11, 3, 1, 0))
        self._commit("dia", 1)
        self.csv("antes")
        antes = self.ruta
        self.csv("resultado")
        os.rename(self.ruta, self.ruta + ".x")
        with self.assertRaisesRegex(comun.Freno, "falta .*_resultado.csv"):
            self._commit("dia", 1, volver=antes)

    def test_corte_entre_la_confirmacion_y_la_cuenta(self):
        uno, dos = self._corrido(datetime(2026, 11, 3, 1, 0)), self._corrido(datetime(2026, 11, 3, 2, 0))
        original = comun.Registro._confirmar

        def confirmar(registro, *args):
            original(registro, *args)
            raise KeyboardInterrupt()

        with patch.object(comun.Registro, "_confirmar", confirmar), self.assertRaisesRegex(comun.Freno, "teclado"):
            self._commit("dia", 2, tanda=1)
        self.assertEqual((uno.date, dos.date), (date(2026, 11, 2), date(2026, 11, 3)))
        self.assertEqual([(f["asiento_id"], f["resultado"]) for f in self.csv("resultado")], [
            (str(uno.id), "por guardar"), (str(uno.id), "guardada"), (str(dos.id), "no alcanzada")])
        self.assertEqual(self._commit("dia", 1, volver=self.ruta), {"guardada": 1})

    # --- El total del diario ---

    def _en_el_medio(self, accion):
        """Hace algo entre la primera tanda y la segunda."""
        original, veces = script.Corrida.intentar, []

        def intentar(*args):
            veces.append(1)
            if len(veces) == 2:
                accion()
            return original(*args)

        return patch.object(script.Corrida, "intentar", intentar)

    def test_un_asiento_agregado_en_la_tanda_la_deshace(self):
        asiento, original = self._corrido(datetime(2026, 11, 3, 1, 0)), script.escribir_fechas

        def escribir(env, asientos, corrida):
            original(env, asientos, corrida)
            env["account.move"].create({"journal_id": asiento.journal_id.id, "date": date(2026, 11, 2)})

        with patch.object(script, "escribir_fechas", escribir):
            self.assertEqual(self._commit("dia", 1), {"deshecha": 1})
        self.assertIn("se agregaron o borraron asientos", self.csv("resultado")[0]["detalle"])
        self.assertEqual(asiento.date, date(2026, 11, 3))

    def test_total_final_con_otra_sesion_registrando(self):
        for corrida, cuando in (("dia", datetime(2026, 11, 3, 1, 0)), ("mes", datetime(2026, 11, 1, 1, 0))):
            with self.subTest(corrida=corrida):
                self._corrido(cuando)
                self._corrido(cuando)
                with self._en_el_medio(lambda: self._corrido(datetime(2026, 11, 2, 18, 0))):
                    self.assertEqual(self._commit(corrida, 2, tanda=1), {"guardada": 2})
                self.assertIn("El total del diario es el mismo", self.texto)

    def test_total_final_no_cuenta_una_venta_que_estaba_en_curso(self):
        """Su asiento tiene un id reservado antes de empezar y se ve recién después."""
        self.env.cr.execute("SELECT nextval('account_move_id_seq')")
        reservado = self.env.cr.fetchone()[0]
        self._corrido(datetime(2026, 11, 3, 1, 0))
        self._corrido(datetime(2026, 11, 3, 1, 0))

        def guarda_la_otra():
            asiento = self._corrido(datetime(2026, 11, 2, 18, 0))
            self.env.flush_all()
            self.env.cr.execute("""
                INSERT INTO account_move
                SELECT (jsonb_populate_record(m, jsonb_build_object('id', %s, 'name', m.name || '-3859'))).*
                FROM account_move m WHERE id = %s""", [reservado, asiento.id])
            self.env.cr.execute("UPDATE account_move_line SET move_id = %s WHERE move_id = %s", [reservado, asiento.id])
            self.env.invalidate_all()

        with self._en_el_medio(guarda_la_otra):
            self.assertEqual(self._commit("dia", 2, tanda=1), {"guardada": 2})
        self.assertIn("El total del diario es el mismo", self.texto)

    def test_total_final_avisa_si_otro_cambia_uno_viejo(self):
        viejo = self._corrido(datetime(2026, 11, 2, 18, 0))
        self._corrido(datetime(2026, 11, 3, 1, 0))
        self._corrido(datetime(2026, 11, 3, 1, 0))
        with self._en_el_medio(lambda: viejo.button_draft()), \
                self.assertRaisesRegex(comun.Freno, "no da.*mirarlo antes de seguir.*2026-11: debe -100.00, haber -100.00, líneas -2"):
            self._commit("dia", 2, tanda=1)
        self.assertEqual([f["resultado"] for f in self.csv("resultado")].count("guardada"), 2)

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

    def _numero_encadenado(self):
        """Uno pasa de noviembre a octubre y libera su número; otro, de diciembre a noviembre, lo toma."""
        primero = self._corrido(datetime(2026, 11, 1, 1, 0))
        segundo = self._corrido(datetime(2026, 12, 1, 1, 0), self.otro)
        originales = primero.name, segundo.name
        self._commit("mes", 2)
        self.assertEqual(segundo.name, originales[0], "el segundo tiene que haber tomado el número liberado")
        self.csv("antes")
        return primero, segundo, originales, self.ruta

    def test_volver_devuelve_un_numero_que_tomo_otro_de_la_misma_corrida(self):
        for tanda in (100, 1):
            with self.subTest(tanda=tanda):
                primero, segundo, originales, ruta = self._numero_encadenado()
                self.assertEqual(self._commit("mes", 2, volver=ruta, tanda=tanda), {"guardada": 2})
                self.assertEqual((primero.name, segundo.name), originales)
                self.assertEqual((primero.date, segundo.date), (date(2026, 11, 1), date(2026, 12, 1)))
                (primero | segundo).write({"state": "draft"})  # fuera del próximo caso

    def test_volver_encadenado_cortado_en_el_medio_y_retomado(self):
        primero, segundo, originales, ruta = self._numero_encadenado()
        horas = iter([a_las(23, 19)()] * 2)
        cuenta = self._commit("mes", 2, volver=ruta, tanda=1, ahora=lambda: next(horas, a_las(23, 20)()))
        self.assertEqual(cuenta, {"guardada": 1, "no alcanzada": 1})
        self.assertEqual(self._commit("mes", 2, volver=ruta), {"guardada": 1, "salteada": 1})
        self.assertEqual((primero.name, segundo.name), originales)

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
