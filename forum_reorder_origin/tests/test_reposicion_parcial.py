# -*- coding: utf-8 -*-
"""Stock insuficiente en origen: repartir y ordenar, en vez de cortar (Forum, 11-12-2026).

Antes, una sola regla cuyo grupo no entraba en el stock del almacén origen abortaba el
«Ordenar» entero con un UserError: con 11 reglas pidiendo 672 sobre 615 disponibles no
salía ninguna. Ahora se ofrece el criterio de distribución, se ordena lo que entra
—completo o incompleto, nunca por menos del múltiplo— y se cierra con el resumen de lo
cumplido y lo pendiente.
"""
from odoo.tests.common import TransactionCase, tagged

from ..models.reposicion_proceso import PARAM_UMBRAL


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestReposicionParcial(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        # Estos tests son del camino inmediato, no del proceso en segundo plano.
        cls.env['ir.config_parameter'].sudo().set_param(PARAM_UMBRAL, '200')
        Almacen = cls.env['stock.warehouse']
        cls.central = Almacen.create({'name': 'Central parcial', 'code': 'PCE'})
        cls.tienda1 = Almacen.create({'name': 'Tienda parcial 1', 'code': 'PT1',
                                      'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        cls.tienda2 = Almacen.create({'name': 'Tienda parcial 2', 'code': 'PT2',
                                      'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        rutas = (cls.tienda1.resupply_route_ids | cls.tienda2.resupply_route_ids).ids
        Producto = cls.env['product.product']
        cls.escaso, cls.holgado, cls.multiplo = Producto.create([
            {'name': nombre, 'type': 'product', 'route_ids': [(6, 0, rutas)]}
            for nombre in ('Escaso parcial', 'Holgado parcial', 'Múltiplo parcial')])
        Quant = cls.env['stock.quant']
        Quant._update_available_quantity(cls.escaso, cls.central.lot_stock_id, 15)
        Quant._update_available_quantity(cls.holgado, cls.central.lot_stock_id, 100)
        Quant._update_available_quantity(cls.multiplo, cls.central.lot_stock_id, 15)

        Orderpoint = cls.env['stock.warehouse.orderpoint']
        cls.op1, cls.op2, cls.op3 = Orderpoint.create([{
            'product_id': producto.id, 'warehouse_id': tienda.id,
            'location_id': tienda.lot_stock_id.id, 'trigger': 'manual',
            # El mínimo tiene que ser > 0: con mínimo 0 y pronóstico 0 el core no pide nada.
            'product_min_qty': 10, 'product_max_qty': 10,
        } for producto, tienda in ((cls.escaso, cls.tienda1), (cls.escaso, cls.tienda2),
                                   (cls.holgado, cls.tienda1))])
        cls.op4, cls.op5 = Orderpoint.create([{
            'product_id': cls.multiplo.id, 'warehouse_id': tienda.id,
            'location_id': tienda.lot_stock_id.id, 'trigger': 'manual',
            'product_min_qty': 10, 'product_max_qty': 10, 'qty_multiple': 10,
        } for tienda in (cls.tienda1, cls.tienda2)])

    # ------------------------------------------------------------------ utilidades
    def _moves(self, producto, tienda):
        return self.env['stock.move'].search([
            ('product_id', '=', producto.id),
            ('location_dest_id', '=', tienda.lot_stock_id.id)])

    def _pedido(self, producto, tienda):
        return sum(self._moves(producto, tienda).mapped('product_uom_qty'))

    def _repartir_y_ordenar(self, reglas, criterio='por_demanda'):
        """Lo que hace la pantalla: «Ordenar» abre el wizard y el wizard ordena."""
        accion = reglas.action_replenish()
        self.assertEqual(accion['res_model'], 'forum.reorder.distribution.wizard')
        wizard = self.env['forum.reorder.distribution.wizard'].with_context(
            **accion['context']).create({'distribution_strategy': criterio})
        resultado = wizard.action_apply_and_order()
        self.assertEqual(resultado['res_model'], 'forum.reorder.result.wizard')
        return self.env['forum.reorder.result.wizard'].browse(resultado['res_id'])

    # ------------------------------------------------------------------ pruebas
    def test_ordenar_sin_stock_abre_el_reparto_en_vez_de_cortar(self):
        accion = (self.op1 | self.op2).action_replenish()
        self.assertEqual(accion['res_model'], 'forum.reorder.distribution.wizard')
        self.assertTrue(accion['context']['forum_ordenar_tras_distribuir'])
        self.assertEqual(set(accion['context']['active_ids']), set((self.op1 | self.op2).ids))
        self.assertFalse(self._moves(self.escaso, self.tienda1), "todavía no se ordenó nada")

    def test_se_ordena_lo_que_entra_completo_e_incompleto(self):
        resumen = self._repartir_y_ordenar(self.op1 | self.op2 | self.op3)
        # 15 disponibles entre dos reglas de 10: la primera entera, la segunda a medias.
        self.assertEqual(self._pedido(self.escaso, self.tienda1), 10)
        self.assertEqual(self._pedido(self.escaso, self.tienda2), 5)
        # La regla cuyo grupo sí alcanzaba se ordena igual: antes la frenaba el error.
        self.assertEqual(self._pedido(self.holgado, self.tienda1), 10)
        self.assertEqual((resumen.completas, resumen.incompletas), (2, 1))
        self.assertEqual((resumen.sin_stock, resumen.con_error), (0, 0))
        self.assertEqual((resumen.qty_requested, resumen.qty_ordered), (30, 25))
        self.assertEqual(resumen.pendiente_ids, self.op2.exists(),
                         "la incompleta queda a mano para volver a ordenarla")
        self.assertTrue(resumen.picking_ids, "el resumen lleva a las operaciones generadas")

    def test_lo_que_no_cierra_el_multiplo_no_se_ordena_y_conserva_su_demanda(self):
        resumen = self._repartir_y_ordenar(self.op4 | self.op5)
        self.assertEqual(self._pedido(self.multiplo, self.tienda1), 10)
        self.assertFalse(self._moves(self.multiplo, self.tienda2),
                         "con 5 sobrantes y múltiplo 10 no se manda nada")
        self.assertEqual((resumen.completas, resumen.incompletas, resumen.sin_stock), (1, 0, 1))
        self.assertEqual(self.op5.qty_to_order, 10, "vuelve a pedir lo suyo")
        self.assertFalse(self.op5.forum_demand_original, "y sin reparto pendiente")
        self.assertEqual(resumen.pendiente_ids, self.op5)
        linea = resumen.line_ids.filtered(lambda l: l.estado == 'sin_stock')
        self.assertEqual(linea.warehouse_id, self.tienda2)
        self.assertEqual((linea.qty_requested, linea.qty_ordered, linea.qty_missing),
                         (10, 0, 10))

    def test_el_criterio_decide_quien_recibe(self):
        resumen = self._repartir_y_ordenar(self.op1 | self.op2, criterio='igualitaria')
        self.assertEqual(self._pedido(self.escaso, self.tienda1)
                         + self._pedido(self.escaso, self.tienda2), 15)
        self.assertEqual(resumen.incompletas, 2, "repartido en partes iguales")

    def test_reponer_al_maximo_reparte_sobre_la_cantidad_maxima(self):
        self.op1.write({'product_min_qty': 5, 'product_max_qty': 10})
        self.op1.qty_to_order = 5
        accion = (self.op1 | self.op2).action_replenish(force_to_max=True)
        self.assertEqual(accion['res_model'], 'forum.reorder.distribution.wizard')
        self.assertEqual(self.op1.qty_to_order, 10, "el máximo se ajusta antes de repartir")

    def test_forzar_desde_el_aviso_sigue_mandando_todo(self):
        accion = (self.op1 | self.op2).action_open_origin_warning_wizard()
        wizard = self.env['forum.reorder.warning.wizard'].browse(accion['res_id'])
        self.assertTrue(wizard.has_unfulfillable)
        wizard.action_force_replenish()
        self.assertEqual(self._pedido(self.escaso, self.tienda1), 10)
        self.assertEqual(self._pedido(self.escaso, self.tienda2), 10)

    def test_sin_faltante_se_ordena_derecho(self):
        res = self.op3.action_replenish()
        self.assertNotEqual((res or {}).get('res_model'),
                            'forum.reorder.distribution.wizard')
        self.assertEqual(self._pedido(self.holgado, self.tienda1), 10)
