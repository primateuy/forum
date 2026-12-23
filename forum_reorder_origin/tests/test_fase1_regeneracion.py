# -*- coding: utf-8 -*-
"""Fase 1 (ticket 3836): la regeneración del informe sale de la pantalla y va al cron.

El 22-12-2026 producción se cayó dos veces porque abrir Reabastecimiento regeneraba el informe
entero dentro de la petición: 4 minutos con miles de reglas bloqueadas. Estas pruebas fijan
que la pantalla no regenera, que el cron produce lo mismo que el core yendo almacén por
almacén, y que respeta el candado y el tope de tiempo.

La regeneración se limita a las ubicaciones de cada prueba: la base de pruebas es una copia
de producción con 43 ubicaciones de reposición y ~800 mil reglas.
"""
import time
from unittest.mock import patch

from odoo import SUPERUSER_ID
from odoo.addons.stock.models.stock_orderpoint import StockWarehouseOrderpoint as OrderpointCore
from odoo.tests.common import TransactionCase, tagged

from ..models.stock_warehouse_orderpoint import PARAM_REGENERACION_SEGUNDOS

RUTA_MODELO = 'odoo.addons.forum_reorder_origin.models.stock_warehouse_orderpoint.StockWarehouseOrderpoint'


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestRegeneracionEnSegundoPlano(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        Almacen = cls.env['stock.warehouse']
        cls.almacen_a = Almacen.create({'name': 'Regeneración A', 'code': 'RGA'})
        cls.almacen_b = Almacen.create({'name': 'Regeneración B', 'code': 'RGB'})
        cls.ubicaciones = cls.almacen_a.lot_stock_id | cls.almacen_b.lot_stock_id
        cls.ubicaciones.replenish_location = True
        cls.cliente = cls.env.ref('stock.stock_location_customers')
        Producto = cls.env['product.product']
        cls.productos = Producto.create([
            {'name': 'Regeneración %s' % i, 'type': 'product'} for i in range(3)])
        # Negativos en los dos almacenes: salidas confirmadas sin stock.
        for almacen, producto, cantidad in (
                (cls.almacen_a, cls.productos[0], 4), (cls.almacen_a, cls.productos[1], 2),
                (cls.almacen_b, cls.productos[1], 7), (cls.almacen_b, cls.productos[2], 3)):
            cls.env['stock.move'].create({
                'name': 'salida', 'product_id': producto.id, 'product_uom_qty': cantidad,
                'product_uom': producto.uom_id.id, 'location_id': almacen.lot_stock_id.id,
                'location_dest_id': cls.cliente.id})._action_confirm()
        cls.avance = cls.env['forum.reorder.regeneracion']._registro()

    def setUp(self):
        super().setUp()
        # Sólo las ubicaciones de esta prueba, para el core y para el cron.
        ubicaciones = self.ubicaciones
        parche = patch.object(OrderpointCore, '_get_orderpoint_locations', autospec=True,
                              side_effect=lambda modelo: ubicaciones.with_env(modelo.env))
        parche.start()
        self.addCleanup(parche.stop)
        self.avance.write({'pendientes': False, 'en_curso_desde': False})
        self.Orderpoint = self.env['stock.warehouse.orderpoint']

    def _foto_reglas(self):
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT product_id, location_id, round(qty_to_order::numeric, 4), active
              FROM stock_warehouse_orderpoint WHERE product_id = ANY(%s)""",
                            [self.productos.ids])
        return set(self.env.cr.fetchall())

    def test_por_almacen_crea_lo_mismo_que_el_core(self):
        with self.env.cr.savepoint(flush=True) as sp:
            OrderpointCore._get_orderpoint_action(self.Orderpoint)
            core = self._foto_reglas()
            sp.rollback()
        self.env.invalidate_all()
        self.assertEqual(self.Orderpoint._forum_regenerar_informe(confirmar=False), 'completa')
        self.assertEqual(self._foto_reglas(), core)
        self.assertEqual(len(core), 4, "una regla por cada negativo de la prueba")
        self.assertFalse(self.avance.pendientes)
        self.assertTrue(self.avance.ultima_completa)

    def test_con_el_candado_tomado_no_hace_nada(self):
        with patch(RUTA_MODELO + '._forum_tomar_candado', return_value=False), \
                patch.object(OrderpointCore, '_get_orderpoint_action', autospec=True) as core:
            self.assertEqual(self.Orderpoint._forum_regenerar_informe(confirmar=False), 'ocupado')
        core.assert_not_called()
        self.assertFalse(self._foto_reglas())

    def test_suelta_el_candado_aunque_falle(self):
        with patch(RUTA_MODELO + '._forum_regenerar_con_candado', side_effect=RuntimeError), \
                patch(RUTA_MODELO + '._forum_soltar_candado') as soltar:
            with self.assertRaises(RuntimeError):
                self.Orderpoint._forum_regenerar_informe(confirmar=False)
        soltar.assert_called_once()

    def test_al_tope_guarda_lo_que_falta_y_sigue_despues(self):
        Parametro = self.env['ir.config_parameter'].sudo()
        Parametro.set_param(PARAM_REGENERACION_SEGUNDOS, '0')
        with patch(RUTA_MODELO + '._forum_seguir_despues') as seguir:
            self.assertEqual(self.Orderpoint._forum_regenerar_informe(confirmar=False), 'sigue')
        seguir.assert_called_once()
        self.assertEqual(self.avance._pendientes(), self.ubicaciones.sorted('id').ids)
        self.assertFalse(self._foto_reglas(), "con tope 0 no llega a ninguna ubicación")

        Parametro.set_param(PARAM_REGENERACION_SEGUNDOS, '480')
        self.assertEqual(self.Orderpoint._forum_regenerar_informe(confirmar=False), 'completa')
        self.assertEqual(len(self._foto_reglas()), 4, "la segunda ejecución sigue y termina")
        self.assertFalse(self.avance._pendientes())

    def test_una_ubicacion_que_falla_no_traba_a_las_demas(self):
        original = OrderpointCore._get_orderpoint_action
        fallida = self.almacen_a.lot_stock_id.id

        def core(modelo):
            if modelo.env.context.get('forum_regenerar_ubicacion_ids') == [fallida]:
                raise ValueError("falla de prueba")
            return original(modelo)

        with patch.object(OrderpointCore, '_get_orderpoint_action', autospec=True,
                          side_effect=core):
            self.assertEqual(self.Orderpoint._forum_regenerar_informe(confirmar=False), 'completa')
        reglas = self._foto_reglas()
        self.assertEqual({fila[1] for fila in reglas}, {self.almacen_b.lot_stock_id.id})
        self.assertIn(str(fallida), self.avance.ultimo_error)

    def test_limpieza_por_tandas_borra_las_repuestas(self):
        repuestas = self.Orderpoint.with_user(SUPERUSER_ID).create([{
            'product_id': producto.id, 'location_id': self.almacen_a.lot_stock_id.id,
            'warehouse_id': self.almacen_a.id, 'trigger': 'manual',
            'product_min_qty': 0, 'product_max_qty': 0} for producto in self.productos])
        self.assertTrue(all(r.qty_to_order <= 0 for r in repuestas))
        manual_de_usuario = self.Orderpoint.with_user(self.env.ref('base.user_admin')).create({
            'product_id': self.productos[0].id, 'location_id': self.almacen_b.lot_stock_id.id,
            'warehouse_id': self.almacen_b.id, 'trigger': 'manual',
            'product_min_qty': 0, 'product_max_qty': 0})
        self.assertTrue(self.Orderpoint._forum_limpiar_repuestas(
            time.time() + 60, confirmar=False, tanda=2))
        self.assertFalse(repuestas.exists())
        self.assertTrue(manual_de_usuario.exists(), "sólo borra las que crea el sistema")

    def test_actualizar_informe_dispara_el_cron_sin_calcular(self):
        cron = self.env.ref('forum_reorder_origin.ir_cron_regenerar_informe')
        with patch.object(type(cron), '_trigger', autospec=True) as disparo, \
                patch.object(OrderpointCore, '_get_orderpoint_action', autospec=True) as core:
            res = self.Orderpoint.forum_encolar_regeneracion()
        disparo.assert_called_once()
        core.assert_not_called()
        self.assertEqual(res['tag'], 'display_notification')

        cron.active = False
        with patch.object(type(cron), '_trigger', autospec=True) as disparo:
            res = self.Orderpoint.forum_encolar_regeneracion()
        disparo.assert_not_called()
        self.assertEqual(res['params']['type'], 'warning')

    def test_el_cron_no_se_apaga_solo(self):
        cron = self.env.ref('forum_reorder_origin.ir_cron_regenerar_informe')
        self.assertEqual(cron.numbercall, -1)
        self.assertEqual(cron.interval_type, 'days')
        self.assertEqual(cron.nextcall.strftime('%H:%M'), '02:30', "23:30 de Uruguay")
