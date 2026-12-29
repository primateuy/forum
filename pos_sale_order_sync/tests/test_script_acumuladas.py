import contextlib
import errno
import io
import os
import socket
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import psycopg2
import pytz

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.pos_sale_order_sync.scripts import comun
from odoo.addons.pos_sale_order_sync.scripts import regularizar_entregas_franquicia as script
from odoo.addons.stock.models.stock_picking import Picking

from .comun_scripts import ComunScripts, TransaccionTest, a_las

DIA = datetime(2026, 12, 26, 15, 0)
NOCHE = datetime(2026, 12, 27, 1, 30)  # 22:30 del 26 en Uruguay
SILENCIO = ("odoo.sql_db", "odoo.addons.pos_sale_order_sync.models.stock_picking")


@tagged("post_install", "-at_install")
class TestScriptAcumuladas(ComunScripts):
    """3859, parte B: el script de las recepciones y entregas acumuladas."""

    PREFIJO = "FRA"
    principal = staticmethod(script.principal)

    def _commit(self, entregas, recepciones, **opciones):
        return self.correr("commit", **{
            "tienda": self.warehouse.id, "tope_entregas": 50, "tope_recepciones": 50,
            "esperadas_entregas": entregas, "esperadas_recepciones": recepciones, "margen": 0, **opciones})

    def _prueba(self, **opciones):
        return self.correr("prueba", **{"tienda": self.warehouse.id, "tope_entregas": 50, "tope_recepciones": 50, **opciones})

    # --- Modos ---

    def test_informe_separa_y_explica_lo_que_queda_afuera(self):
        entrega, recepcion = self._venta([(self.product, 2), (self.otro, -1)], NOCHE)
        # La tienda es de franquicia por la configuración de su caja, aunque la venta no tenga ticket.
        entrega.sale_id.pos_franquicia_order_ids.config_id.write({
            "crear_order_venta": True, "tipo_pedido_venta_id": self.env["sale.order.type"].create({
                "name": "Franquicia 3859", "warehouse_id": self.warehouse.id, "company_id": self.company.id}).id})
        self._venta([(self.product, 3), (self.otro, -1)], DIA, ticket=False)
        proveedor = self.env.ref("stock.stock_location_suppliers")
        deposito = self.env["stock.picking"].create({
            "picking_type_id": self.warehouse.in_type_id.id, "location_id": proveedor.id,
            "location_dest_id": self.stock.id, "group_id": entrega.group_id.id,
            "move_ids": [(0, 0, {
                "name": "Del depósito", "product_id": self.product.id, "product_uom_qty": 4,
                "location_id": proveedor.id, "location_dest_id": self.stock.id, "group_id": entrega.group_id.id,
            })],
        })
        deposito.action_confirm()
        en_espera, _nada = self._venta([(self.product, 1)], DIA)
        en_espera.move_ids.state = "waiting"
        cuenta = self.correr("informe", tienda=self.warehouse.id)
        self.assertEqual(cuenta, {"entrega": 1, "recepcion": 1})
        self.assertEqual((entrega.state, recepcion.state), ("confirmed", "assigned"))
        self.assertRegex(self.texto, r"Tienda 3859 +1 +2 +1 +1 +2")
        for motivo in ("no tiene ticket del PDV", "no viene del cliente", "en espera de otra operación"):
            self.assertIn(motivo, self.texto)
        filas = self.csv("informe_lista")
        self.assertEqual({(f["tipo"], f["cantidad"], f["fecha_asiento"]) for f in filas},
                         {("entrega", "-2.0", "2026-12-26"), ("recepcion", "1.0", "2026-12-26")})

    def test_informe_no_puede_escribir(self):
        self._venta([(self.product, -1)], DIA)

        def escribir(*args):
            self.env.cr.execute("UPDATE res_company SET write_date = write_date")

        with patch.object(script, "imprimir_informe", escribir), mute_logger("odoo.sql_db"), \
                self.assertRaises(psycopg2.errors.ReadOnlySqlTransaction):
            self.correr("informe")

    def test_prueba_valida_y_deshace(self):
        entrega, recepcion = self._venta([(self.product, 2), (self.otro, -1)], NOCHE)
        self.assertEqual(self._prueba(), {"probada": 2})
        self.assertEqual((entrega.state, recepcion.state), ("confirmed", "assigned"))
        self.assertEqual({f["resultado"] for f in self.csv("prueba_resultado")}, {"probada"})
        self.assertFalse(entrega.move_ids.stock_valuation_layer_ids)

    def test_commit_valida_con_la_fecha_de_la_venta_y_repetir_no_cambia_nada(self):
        entrega, recepcion = self._venta([(self.product, 2), (self.otro, -1)], NOCHE)
        sin_ticket, _r = self._venta([(self.product, 3)], DIA, ticket=False)
        self.assertEqual(self._commit(1, 1), {"guardada": 2})
        self.assertEqual((entrega.state, recepcion.state, sin_ticket.state), ("done", "done", "confirmed"))
        self.assertEqual(self._fechas_asientos(entrega) | self._fechas_asientos(recepcion), {date(2026, 12, 26)})
        self.assertEqual((self._en_stock(self.product), self._en_stock(self.otro)), (-2, 1))
        filas = {f["tipo"]: f for f in self.csv("commit_resultado")}  # vale la última anotación
        self.assertEqual((filas["entrega"]["cantidad"], filas["recepcion"]["cantidad"]), ("-2.0", "1.0"))
        self.assertEqual(filas["recepcion"]["asiento"], recepcion.move_ids.account_move_ids.name)
        self.assertEqual(filas["recepcion"]["movimiento_id"], str(recepcion.move_ids.id))
        self.assertEqual(self._commit(0, 0), {})
        self.assertEqual(len(recepcion.move_ids.stock_valuation_layer_ids), 1)

    def test_el_tope_es_por_tipo(self):
        self._venta([(self.product, 2), (self.otro, -1)], DIA)
        self._venta([(self.product, 2), (self.otro, -1)], DIA)
        cuenta = self._commit(2, 2, tope_entregas=0, tope_recepciones=1)
        self.assertEqual(cuenta, {"guardada": 1})

    # --- Frenos ---

    def test_frenos_de_opciones(self):
        self.frena("modo desconocido", "aplicar")
        self.frena("opciones desconocidas: FRA_APLICAR", "informe", aplicar=1)
        self.frena("exige FRA_TIENDA, FRA_TOPE_ENTREGAS", "prueba")
        self.frena("exige FRA_ESPERADAS_ENTREGAS", "commit", tienda=self.warehouse.id, tope_entregas=1, tope_recepciones=1)
        self.frena("número entero", "prueba", tope_entregas="-1")
        self.frena("coincide con 0 almacenes", "informe", tienda="Tienda 38")
        self.frena("ruta completa", "informe", salida="relativa")
        self.frena("ruta completa", "informe", salida=os.path.join(self.salida, "no_existe"))
        self.frena("número entero", "prueba", tope_entregas="²")
        self.frena("coincide con 0 almacenes", "informe", tienda="²")
        self.frena("no se puede leer", "informe", volver=os.path.join(self.salida, "nada.csv"))
        with self.assertRaisesRegex(comun.Freno, "el margen es 11 y el máximo es 10"):
            self._commit(0, 0, margen=11)
        os.chmod(self.salida, 0o500)
        self.addCleanup(os.chmod, self.salida, 0o700)
        if not os.access(self.salida, os.W_OK):  # como root siempre hay permiso
            self.frena("no hay permiso", "informe")

    def test_frena_si_el_conteo_no_es_el_esperado(self):
        entrega, _r = self._venta([(self.product, 2)], DIA)
        with self.assertRaisesRegex(comun.Freno, "entregas: hay 1 y se esperaban 3, con margen 0"):
            self._commit(3, 0, margen=10)  # con menos de 10 no hay margen
        with self.assertRaisesRegex(comun.Freno, "entregas: hay 1 y se esperaban 0, con margen 0"):
            self._commit(0, 0, margen=10)
        comun.controlar_conteo("x", 97, 100, 3)
        comun.controlar_conteo("x", 28, 30, 10)
        for encontradas, esperadas, margen in ((96, 100, 3), (26, 30, 10), (189, 200, 10)):
            with self.subTest(esperadas=esperadas), self.assertRaises(comun.Freno):
                comun.controlar_conteo("x", encontradas, esperadas, margen)
        self.assertEqual(entrega.state, "confirmed")

    def test_frena_fuera_de_horario(self):
        for hora in ((22, 29), (23, 20), (10, 0)):
            with self.assertRaisesRegex(comun.Freno, "sólo se escribe de 22:30 a 23:20"):
                self._prueba(ahora=a_las(*hora))
        self.env["ir.config_parameter"].sudo().set_param("database.is_neutralized", False)
        with self.assertRaisesRegex(comun.Freno, "base de prueba neutralizada"):
            self._prueba(ahora=a_las(10), fuera_de_horario=1)

    def test_frena_con_fecha_de_bloqueo(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        self.company.sudo().tax_lock_date = date(2026, 1, 31)
        with self.assertRaisesRegex(comun.Freno, "tax_lock_date = 2026-01-31"):
            self._commit(0, 1)
        self.assertEqual(recepcion.state, "assigned")
        self.correr("informe", tienda=self.warehouse.id)
        self.assertIn("tax_lock_date = 2026-01-31", self.texto)

    def test_candado_contra_otra_corrida_y_contra_el_cron(self):
        cron = self.env.ref("pos_sale_order_sync.ir_cron_validar_entregas_franquicia")
        tomar_cron = "SELECT id FROM ir_cron WHERE id = %s FOR NO KEY UPDATE NOWAIT"
        with comun.Candado(self.env):
            with self.assertRaisesRegex(comun.Freno, "otra corrida"):
                self._prueba()
            with self.registry._db.cursor() as otra, self.assertRaises(psycopg2.OperationalError):
                otra.execute(tomar_cron, [cron.id], log_exceptions=False)
        with self.registry._db.cursor() as otra:
            otra.execute(tomar_cron, [cron.id])
            with self.assertRaisesRegex(comun.Freno, "cron de validación"):
                self._prueba()
        self._prueba()  # libre de nuevo

    # --- En el medio de la corrida ---

    def test_corte_por_horario_guarda_lo_hecho_y_se_retoma(self):
        _e, primera = self._venta([(self.product, -1)], DIA)
        _e, segunda = self._venta([(self.product, -1)], DIA)
        horas = iter([a_las(23, 19)()] * 4)  # al empezar, y antes de la primera
        cuenta = self._commit(0, 2, ahora=lambda: next(horas, a_las(23, 20)()))
        self.assertEqual(cuenta, {"guardada": 1, "no alcanzada": 1})
        self.assertEqual((primera.state, segunda.state), ("done", "assigned"))
        self.assertIn("corte por horario a las 23:20", self.csv("commit_resultado")[-1]["detalle"])
        self.assertEqual(self._commit(0, 1), {"guardada": 1})
        self.assertEqual(segunda.state, "done")

    def test_un_error_no_corta_y_queda_con_nota(self):
        _e, mala = self._venta([(self.product, -1)], DIA)
        _e, buena = self._venta([(self.product, -1)], DIA)
        original = Picking.button_validate

        def validar(pickings):
            if mala in pickings:
                pickings.env.cr.execute("SELECT 1/0")
            return original(pickings)

        with patch.object(Picking, "button_validate", validar), mute_logger(*SILENCIO):
            self.assertEqual(self._commit(0, 2), {"error": 1, "guardada": 1})
        self.assertEqual((mala.state, buena.state), ("assigned", "done"))
        self.assertIn("No se pudo validar automáticamente", mala.message_ids[:1].body)
        self.assertEqual(self._commit(0, 1), {"guardada": 1})

    # --- Cortes justo al guardar ---

    def _cortar(self, antes=None, despues=None, contesta=True):
        """Corta la segunda operación justo antes o justo después de guardarla."""
        _e, primera = self._venta([(self.product, -1)], DIA)
        _e, segunda = self._venta([(self.product, -1)], DIA)
        original, veces = TransaccionTest.guardar, []

        def guardar(tx):
            veces.append(1)
            tx.al_guardar = (antes, despues) if len(veces) == 2 else None
            return original(tx)

        with patch.object(TransaccionTest, "guardar", guardar), patch.object(TransaccionTest, "contesta", contesta), \
                self.assertRaisesRegex(comun.Freno, ""):
            self._commit(0, 2)
        return primera, segunda, [f["resultado"] for f in self.csv("commit_resultado")]

    def test_corte_justo_despues_de_guardar(self):
        """La base guardó: el CSV no puede decir otra cosa."""
        for error in (KeyboardInterrupt(), psycopg2.OperationalError("server closed the connection")):
            with self.subTest(error=type(error).__name__):
                _p, segunda, anotado = self._cortar(despues=error)
                self.assertEqual(segunda.state, "done")
                self.assertEqual(anotado, ["por guardar", "guardada", "por guardar", "guardada"])

    def test_corte_entre_la_confirmacion_y_la_cuenta(self):
        """Ya está anotada «guardada»: no puede terminar como «no alcanzada»."""
        _e, primera = self._venta([(self.product, -1)], DIA)
        _e, segunda = self._venta([(self.product, -1)], DIA)
        original = comun.Registro._confirmar

        def confirmar(registro, *args):
            original(registro, *args)
            raise KeyboardInterrupt()

        with patch.object(comun.Registro, "_confirmar", confirmar), self.assertRaisesRegex(comun.Freno, "teclado"):
            self._commit(0, 2)
        self.assertEqual((primera.state, segunda.state), ("done", "assigned"))
        self.assertEqual([(f["operacion_id"], f["resultado"]) for f in self.csv("commit_resultado")], [
            (str(primera.id), "por guardar"), (str(primera.id), "guardada"), (str(segunda.id), "no alcanzada")])
        self.assertIn("1 guardada, 1 no alcanzada", self.texto)
        self.assertEqual(self._commit(0, 1, volver=self.ruta), {"guardada": 1})

    def test_linea_con_valor_cero(self):
        """Odoo no crea asiento: ni validar ni volver lo pueden exigir, tampoco después de un corte."""
        self.product.sudo().with_company(self.company).with_context(disable_auto_svl=True).standard_price = 0
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        self.assertEqual(self._commit(0, 1), {"guardada": 1})
        self.assertFalse(recepcion.move_ids.account_move_ids)
        self.assertTrue(recepcion.move_ids.stock_valuation_layer_ids)
        self.csv("commit_resultado")
        self.assertEqual(self._commit(0, 1, volver=self.ruta), {"guardada": 1})
        _p, segunda, anotado = self._cortar(despues=psycopg2.OperationalError("se cayó"), contesta=False)
        self.assertEqual((segunda.state, anotado[-1]), ("done", "sin confirmar"))
        self.assertEqual(self._commit(0, 2, volver=self.ruta), {"guardada": 2})

    def test_avisa_si_el_costo_no_se_puede_estimar(self):
        estandar = self.env["product.product"].create({
            "name": "Estándar 3859", "detailed_type": "product", "standard_price": 100.0,
            "categ_id": self.env["product.category"].create({
                "name": "Estándar 3859", "property_cost_method": "standard", "property_valuation": "real_time"}).id})
        _e, recepcion = self._venta([(estandar, -1)], DIA)
        self.correr("informe", tienda=self.warehouse.id)
        self.assertIn(f"1 operación(es) traen productos cuyo costo no es FIFO ni promedio. Sus correcciones no están "
                      f"estimadas: {recepcion.name}", self.texto)
        self._venta([(self.otro, -1)], DIA)
        recepcion.action_cancel()
        self.correr("informe", tienda=self.warehouse.id)
        self.assertNotIn("no están estimadas", self.texto)

    def test_corte_justo_antes_de_guardar(self):
        _p, segunda, anotado = self._cortar(antes=KeyboardInterrupt())
        self.assertEqual(segunda.state, "assigned")
        self.assertEqual(anotado, ["por guardar", "guardada", "por guardar", "deshecha"])

    def test_si_la_base_no_contesta_queda_sin_confirmar_y_la_vuelta_la_mira(self):
        _p, segunda, anotado = self._cortar(despues=psycopg2.OperationalError("se cayó"), contesta=False)
        self.assertEqual(anotado[-1], "sin confirmar")
        self.assertEqual(self._commit(0, 2, volver=self.ruta), {"guardada": 2})
        self.assertEqual(segunda.move_ids.returned_move_ids.state, "done")

    def test_la_vuelta_no_devuelve_lo_que_no_guardo_esa_corrida(self):
        _p, segunda, anotado = self._cortar(antes=psycopg2.OperationalError("se cayó"), contesta=False)
        self.assertEqual((segunda.state, anotado[-1]), ("assigned", "sin confirmar"))
        ruta, numero = self.ruta, self.csv("commit_resultado")[-1]["asiento"]
        # Después la valida otro, y Odoo le da el mismo número de asiento que se había deshecho.
        segunda._franquicia_validar_entrega(fecha_contable=DIA.date())
        self.assertEqual(segunda.move_ids.account_move_ids.name, numero)
        self.assertEqual(self._commit(0, 2, volver=ruta), {"guardada": 1, "salteada": 1})
        self.assertFalse(segunda.move_ids.returned_move_ids)

    def _disco_lleno(self, desde, bytes_escritos=0):
        """El disco se llena en el bloque número ``desde`` del CSV de resultado, con parte ya escrita."""
        original, veces = comun.Csv._escribir, []

        def escribir(registro, datos):
            if isinstance(registro, comun.Registro):
                veces.append(1)
                if len(veces) >= desde:
                    original(registro, datos[:bytes_escritos])
                    raise OSError(errno.ENOSPC, "No queda espacio en el disco")
            return original(registro, datos)

        return patch.object(comun.Csv, "_escribir", escribir)

    def test_un_bloque_entra_entero_o_no_entra(self):
        """Con el disco lleno en cualquier punto de la segunda anotación, vale la primera."""
        for punto in (0, 1, 40, 90, 130):
            with self.subTest(punto=punto):
                _e, recepcion = self._venta([(self.product, -1)], DIA)
                with self._disco_lleno(3, punto), self.assertRaisesRegex(comun.Freno, "No queda espacio"):
                    self._commit(0, 1)
                self.assertEqual(recepcion.state, "done")
                self.assertEqual([f["resultado"] for f in self.csv("commit_resultado")], ["por guardar"])

    def test_si_no_se_puede_anotar_no_se_guarda(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        with self._disco_lleno(2), self.assertRaisesRegex(comun.Freno, "No queda espacio"):  # 1: encabezado
            self._commit(0, 1)
        self.assertEqual(recepcion.state, "assigned")
        self.assertIn("El CSV quedó incompleto", self.texto)

    def test_disco_lleno_despues_de_guardar(self):
        """Queda «por guardar» en el CSV, y la vuelta atrás la encuentra en la base."""
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        with self._disco_lleno(3), self.assertRaisesRegex(comun.Freno, "No queda espacio"):
            self._commit(0, 1)
        self.assertEqual(recepcion.state, "done")
        filas = self.csv("commit_resultado")
        self.assertEqual(filas[0]["resultado"], "por guardar")
        self.assertEqual(filas[0]["asiento"], recepcion.move_ids.account_move_ids.name)
        self.assertEqual(self._commit(0, 1, volver=self.ruta), {"guardada": 1})

    def test_una_fila_cortada_no_tapa_a_la_sana(self):
        """La confirmación quedó por la mitad, en cualquier punto: vale la «por guardar» y se mira la base."""
        _e, recepcion = self._venta([(self.product, -1), (self.otro, -1)], DIA)
        self._commit(0, 1)
        self.csv("commit_resultado")
        with open(self.ruta, "rb") as archivo:
            datos = archivo.read()
        # Encabezado, dos «por guardar» y dos «guardada».
        limites = [i + 2 for i in range(len(datos)) if datos[i:i + 2] == b"\r\n"]
        self.assertEqual(len(limites), 5)
        for corte in range(limites[2], limites[4] - 2):
            with open(self.ruta, "wb") as archivo:
                archivo.write(datos[:corte])
            with contextlib.redirect_stdout(io.StringIO()):
                (vuelta,) = script.leer_vuelta(self.ruta)
            self.assertEqual((len(vuelta.lineas), vuelta.dudosa), (2, True), f"cortado en el byte {corte}")
        self.assertEqual(self._commit(0, 1, volver=self.ruta), {"guardada": 1})
        self.assertEqual(set(recepcion.move_ids.returned_move_ids.mapped("state")), {"done"})

    def test_una_fila_cambiada_en_el_medio_frena(self):
        self._venta([(self.product, -1)], DIA)
        self._commit(0, 1)
        self.csv("commit_resultado")
        with open(self.ruta, encoding="utf-8", newline="") as archivo:
            texto = archivo.read()
        with open(self.ruta, "w", encoding="utf-8", newline="") as archivo:
            archivo.write(texto.replace("por guardar", "por guardaX", 1))
        with self.assertRaisesRegex(comun.Freno, "no cierra la fila 2"):
            self._commit(0, 1, volver=self.ruta)

    # --- Otras sesiones ---

    def test_un_choque_se_reintenta_y_si_sigue_se_saltea(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        original, veces = Picking.button_validate, []

        def validar(pickings):
            veces.append(1)
            if len(veces) <= choques:
                raise UserError("envuelto") from psycopg2.errors.lookup("55P03")("canceling statement due to lock timeout")
            return original(pickings)

        # psycopg2 no deja armar un error con su código: se lo pone la clase.
        with patch.object(Picking, "button_validate", validar), patch.object(comun, "sleep"), \
                patch.object(comun, "es_choque", lambda e: "envuelto" in str(e)):
            choques = 4
            self.assertEqual(self._commit(0, 1), {"salteada": 1})
            self.assertIn("1 quedaron pendientes por choque con otra sesión: repetir el informe", self.texto)
            self.assertFalse([m for m in recepcion.message_ids if "No se pudo validar" in (m.body or "")])
            veces.clear()
            choques = 2
            self.assertEqual(self._commit(0, 1), {"guardada": 1})
            self.assertIn("Reintentos por otra sesión: 2", self.texto)

    def test_reconoce_un_choque_de_verdad(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        with self.registry._db.cursor() as otra:
            otra.execute("SELECT id FROM ir_cron ORDER BY id LIMIT 1 FOR UPDATE")  # una fila que el test no toca
            cron = otra.fetchone()[0]
            with self.env.cr.savepoint():
                self.env.cr.execute("SET LOCAL lock_timeout = '50ms'")
                with self.assertRaises(UserError) as capturado, mute_logger("odoo.sql_db"):
                    try:
                        self.env.cr.execute("UPDATE ir_cron SET write_date = write_date WHERE id = %s", [cron])
                    except psycopg2.Error as error:
                        raise UserError("envuelto") from error
        self.assertTrue(comun.es_choque(capturado.exception))
        self.assertFalse(comun.es_choque(UserError("otra cosa")))

    # --- La tienda está vendiendo ---

    def _caja(self, minutos=None, llegada=None, tienda=None, abierta=True):
        """Caja de la tienda, con una venta hace ``minutos`` (la llegada al servidor puede ser otra)."""
        tipo = self.env["sale.order.type"].create({
            "name": "Franquicia 3859", "warehouse_id": (tienda or self.warehouse).id, "company_id": self.company.id})
        ticket = self._ticket(self.env["sale.order"])
        ticket.config_id.tipo_pedido_venta_id = tipo
        self.env.flush_all()
        ahora = a_las(22, 45)().astimezone(pytz.utc).replace(tzinfo=None)
        if minutos is None:
            self.env.cr.execute("DELETE FROM pos_order WHERE id = %s", [ticket.id])
        else:
            hora = ahora - timedelta(minutes=minutos)
            self.env.cr.execute("UPDATE pos_order SET date_order = %s, create_date = %s WHERE id = %s", [
                hora, ahora - timedelta(minutes=llegada if llegada is not None else minutos), ticket.id])
        self.env.cr.execute("UPDATE pos_session SET state = %s WHERE id = %s", [
            "opened" if abierta else "closed", ticket.session_id.id])
        self.env.invalidate_all()
        return ticket

    def test_no_empieza_si_la_tienda_esta_vendiendo(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        self._caja(minutos=14)
        for correr in (self._prueba, lambda: self._commit(0, 1)):
            with self.assertRaisesRegex(comun.Vendiendo, "Tienda 3859 está vendiendo: última venta 29/12 22:31"):
                correr()
        self.assertEqual(recepcion.state, "assigned")
        self.correr("informe", tienda=self.warehouse.id)  # el informe no frena
        self.assertRegex(self.texto, r"Tienda 3859 +cajas abiertas: 1. Última venta: 29/12 22:31")

    def test_vale_la_hora_en_que_la_venta_llego_al_servidor(self):
        self._venta([(self.product, -1)], DIA)
        self._caja(minutos=180, llegada=5)
        with self.assertRaisesRegex(comun.Vendiendo, "22:40"):
            self._commit(0, 1)

    def test_ventas_que_no_frenan(self):
        otra = self.env["stock.warehouse"].create({"name": "Otra 3859", "code": "O3859", "company_id": self.company.id})
        self._caja(minutos=16)  # hace más de 15 minutos
        self._caja()  # caja abierta sin ventas
        self._caja(minutos=2, abierta=False)  # ya cerró
        self._caja(minutos=2, tienda=otra)  # otra tienda
        self._venta([(self.product, -1)], DIA)
        self.assertEqual(self._commit(0, 1), {"guardada": 1})

    def test_una_venta_en_el_medio_para_limpio_y_se_retoma(self):
        _e, primera = self._venta([(self.product, -1)], DIA)
        _e, segunda = self._venta([(self.product, -1)], DIA)
        original = script.validar_operacion

        def validar(*args):
            datos = original(*args)
            self._caja(minutos=0)  # entra una venta mientras se valida la primera
            return datos

        with patch.object(script, "validar_operacion", validar), patch.object(comun.Externos, "nuevos", lambda e: []), \
                self.assertRaisesRegex(comun.Vendiendo, "está vendiendo"):
            self._commit(0, 2)
        self.assertEqual((primera.state, segunda.state), ("done", "assigned"))
        self.assertEqual([f["resultado"] for f in self.csv("commit_resultado")], ["por guardar", "guardada", "no alcanzada"])
        mas_tarde = a_las(23, 5)
        self.assertEqual(self._commit(0, 1, ahora=mas_tarde), {"guardada": 1})

    # --- Cómo termina ---

    def test_codigos_de_salida(self):
        casos = (({"guardada": 2}, None), ({"entrega": 1}, None), ({"guardada": 1, "salteada": 1}, 3), ({"error": 1}, 3),
                 (comun.Freno("x"), 2), (comun.Vendiendo("x"), 4), (KeyboardInterrupt(), 2))
        for que, codigo in casos:
            def principal(_env, que=que):
                if isinstance(que, BaseException):
                    raise que
                return que

            with self.subTest(que=que), contextlib.redirect_stdout(io.StringIO()):
                cr = MagicMock()
                if codigo is None:
                    comun.ejecutar(principal, MagicMock(cr=cr))
                    continue
                with self.assertRaisesRegex(SystemExit, str(codigo)):
                    comun.ejecutar(principal, MagicMock(cr=cr))

    def test_en_la_prueba_cada_operacion_se_estima_sola(self):
        """La segunda devolución depende de la primera en la corrida, y no en la prueba."""
        costo = self.product.sudo().with_company(self.company).with_context(disable_auto_svl=True)
        vendida, _r = self._venta([(self.product, 1)], DIA)
        vendida._franquicia_validar_entrega(fecha_contable=DIA.date())
        costo.standard_price = 130
        self._venta([(self.product, -1)], DIA)
        self._venta([(self.product, -1)], DIA)
        self._prueba()
        self.assertEqual([f["correccion_real"] for f in self.csv("prueba_resultado")], ["-30.0", "-30.0"])
        self.assertIn("Correcciones de costo: 2 de 2 dieron lo estimado", self.texto)
        self.assertIn("No sumar sus correcciones", self.texto)
        self.assertIn("es el del informe: -30.00 en 1 línea", self.texto)
        self._commit(0, 2)
        ultimas = {f["operacion_id"]: f for f in self.csv("commit_resultado")}
        self.assertEqual([f["correccion_real"] for f in ultimas.values()], ["-30.0", ""])

    def test_saltea_lo_que_otro_cambio_en_el_medio(self):
        _e, validada = self._venta([(self.product, -1)], DIA)
        _e, cambiada = self._venta([(self.product, -1)], DIA)
        vueltas = []

        def ahora():
            vueltas.append(1)
            if len(vueltas) == 2:  # ya armado el plan, antes de la primera
                validada._franquicia_validar_entrega()
                cambiada.move_ids.product_uom_qty = 5
            return a_las(22, 45)()

        self.assertEqual(self._commit(0, 2, ahora=ahora), {"salteada": 2})
        self.assertEqual([f["detalle"] for f in self.csv("commit_resultado")],
                         ["ya no está pendiente: estado done", "cambiaron sus productos o cantidades"])
        self.assertEqual(cambiada.state, "assigned")

    # --- Nada hacia afuera y ninguna configuración ---

    def _con_efecto(self, efecto):
        original = Picking.button_validate

        def validar(pickings):
            efecto()
            return original(pickings)

        return patch.object(Picking, "button_validate", validar)

    def test_deshace_si_iba_a_salir_un_correo(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        with self._con_efecto(lambda: self.env["mail.mail"].sudo().create({"subject": "3859"})):
            self.assertEqual(self._commit(0, 1), {"deshecha": 1})
        self.assertIn("1 en mail_mail", self.csv("commit_resultado")[0]["detalle"])
        self.assertEqual(recepcion.state, "assigned")

    def test_para_si_algo_intenta_conectarse(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        _e, otra = self._venta([(self.product, -1)], DIA)

        def conectar():
            try:
                socket.create_connection(("192.0.2.1", 443), timeout=1)
            except OSError:
                pass  # como hacen WIS y CFE: atrapan el error y siguen

        with self._con_efecto(conectar), self.assertRaisesRegex(comun.Freno, "192.0.2.1:443"):
            self._commit(0, 2)
        self.assertEqual((recepcion.state, otra.state), ("assigned", "assigned"))
        self.assertEqual([f["resultado"] for f in self.csv("commit_resultado")], ["deshecha", "no alcanzada"])

    def test_no_cambia_configuracion(self):
        self.company.sudo().stock_move_sms_validation = True
        self._venta([(self.product, 2), (self.otro, -1)], DIA)
        antes = comun.huella_configuracion(self.env)
        self.correr("informe", tienda=self.warehouse.id)
        self._prueba()
        self._commit(1, 1)
        self.assertEqual(comun.huella_configuracion(self.env), antes)

    def test_deshace_si_cambia_configuracion(self):
        _e, recepcion = self._venta([(self.product, -1)], DIA)
        with self._con_efecto(lambda: self.company.sudo().write({"stock_move_sms_validation": False, "street": "x3859"})):
            self.assertEqual(self._commit(0, 1), {"deshecha": 1})
        self.assertIn("cambió configuración: res_company", self.csv("commit_resultado")[0]["detalle"])
        self.assertEqual(recepcion.state, "assigned")

    # --- Costos ---

    def test_la_correccion_estimada_es_la_real(self):
        """Se vende sin stock a 100, el costo pasa a 130 y después vuelve mercadería."""
        costo = self.product.sudo().with_company(self.company).with_context(disable_auto_svl=True)
        vendida, _r = self._venta([(self.product, 3)], DIA)
        vendida._franquicia_validar_entrega(fecha_contable=DIA.date())
        costo.standard_price = 130
        self._venta([(self.product, -1)], NOCHE)
        self._venta([(self.product, 1), (self.otro, -1)], DIA)
        self._venta([(self.product, -4)], DIA)
        self.correr("informe", tienda=self.warehouse.id)
        self.assertRegex(self.texto, r"T3859-0 .* en .*, con la fecha de la venta")
        self._prueba()
        filas = [f for f in self.csv("prueba_resultado") if f["codigo"] == "T3859-0"]
        self.assertEqual([f["correccion_estimada"] for f in filas], [f["correccion_real"] for f in filas])
        self.assertEqual(filas[0]["correccion_real"], "-30.0")
        self.assertEqual((filas[0]["correccion_fecha"], filas[0]["correccion_empresa"]), ("2026-12-26", self.company.name))

    # --- Vuelta atrás ---

    def test_volver_devuelve_cada_operacion(self):
        entrega, recepcion = self._venta([(self.product, 2), (self.otro, -1)], NOCHE)
        self._commit(1, 1)
        self.csv("commit_resultado")
        ruta = self.ruta
        self.assertEqual(self._commit(1, 1, volver=ruta), {"guardada": 2})
        self.assertEqual((self._en_stock(self.product), self._en_stock(self.otro)), (0, 0))
        for original in (entrega, recepcion):
            devolucion = original.move_ids.returned_move_ids.picking_id
            self.assertEqual(devolucion.state, "done")
            self.assertEqual(self._fechas_asientos(devolucion), {date(2026, 12, 26)})
        self.assertEqual(entrega.sale_id.order_line.mapped("qty_delivered"), [0, 0])
        self.assertEqual({f["cantidad"] for f in self.csv("commit_resultado")}, {"2.0", "-1.0"})
        self.assertEqual(self._commit(1, 1, volver=ruta), {"salteada": 2})
