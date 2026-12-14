# -*- coding: utf-8 -*-
"""Fase 0: la demanda sobre stock >= 0, el tope de cantidad y quién puede ordenar.

Los tres controles nacen del mismo hallazgo: una venta con un código de barras tecleado en
la celda de cantidad dejó el quant de una bolsa en −18.795.032.010.284 y la regla pidió
exactamente eso. Ver el change_log de la 17.0.2.9.0.
"""
from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.forum_reorder_origin.models.stock_warehouse_orderpoint import (
    PARAM_TOPE_GLOBAL,
)


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestDemandaSobreStockNoNegativo(TransactionCase):
    """0.8 — un pronóstico negativo vale cero para la reposición."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        Almacen = cls.env['stock.warehouse']
        cls.central = Almacen.create({'name': 'Central fase0', 'code': 'F0C'})
        cls.tienda = Almacen.create({'name': 'Tienda fase0', 'code': 'F0T',
                                     'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        cls.producto = cls.env['product.product'].create({
            'name': 'Producto fase0', 'type': 'product',
            'route_ids': [(6, 0, cls.tienda.resupply_route_ids.ids)]})

    def _regla(self, minimo=10, maximo=20, multiplo=1):
        return self.env['stock.warehouse.orderpoint'].create({
            'product_id': self.producto.id, 'warehouse_id': self.tienda.id,
            'location_id': self.tienda.lot_stock_id.id, 'trigger': 'manual',
            'product_min_qty': minimo, 'product_max_qty': maximo,
            'qty_multiple': multiplo})

    def _dejar_stock_en(self, cantidad):
        """Deja el quant de la tienda en `cantidad` (sirve para negativos)."""
        quant = self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': self.producto.id,
            'location_id': self.tienda.lot_stock_id.id,
            'inventory_quantity': cantidad})
        quant.action_apply_inventory()

    def test_pronostico_negativo_no_se_suma_al_pedido(self):
        """El caso del criterio de aceptación: −50 con mín 10 y máx 20 pide 20, no 70."""
        self._dejar_stock_en(-50)
        regla = self._regla(minimo=10, maximo=20)
        self.assertEqual(regla.qty_forecast, -50, "el pronóstico tiene que quedar en −50")
        self.assertEqual(
            regla.qty_to_order, 20,
            "con el agujero en cero se repone hasta el máximo, no el máximo más el agujero")

    def test_pronostico_positivo_sigue_dando_lo_del_core(self):
        self._dejar_stock_en(5)
        regla = self._regla(minimo=10, maximo=20)
        self.assertEqual(regla.qty_to_order, 15,
                         "con stock positivo el cálculo es el del core: 20 − 5")

    def test_el_multiplo_se_respeta_con_pronostico_negativo(self):
        """El redondeo hacia arriba al múltiplo es el mismo que hace el core."""
        self._dejar_stock_en(-50)
        regla = self._regla(minimo=10, maximo=20, multiplo=16)
        self.assertEqual(regla.qty_to_order, 32,
                         "20 redondeado hacia arriba al múltiplo de 16 es 32")

    def test_sin_minimo_ni_maximo_no_se_pide_nada(self):
        """Las 19 reglas rotas de Forum tenían mín y máx en 0 y pedían billones.

        El número es el de MINAS y no el de Faringol —18.795.032.010.284, el más grande de
        la base— porque a esa magnitud Odoo no deja ni aplicar el ajuste de inventario:
        `float_round(18795032010284.0, precision_rounding=0.01)` devuelve …284,01 y
        `stock.move.line._action_done` lo rechaza por precisión de redondeo. Es un límite
        del core, no de esto, y de paso explica por qué el stock de esas sucursales no se
        puede corregir con un ajuste de inventario por el total.
        """
        self._dejar_stock_en(-9065002002)
        regla = self._regla(minimo=0, maximo=0, multiplo=0)
        self.assertEqual(regla.qty_to_order, 0,
                         "sin mínimo ni máximo no hay nada que reponer, haya el agujero que haya")


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestTopeDeCantidad(TransactionCase):
    """0.7 — el tope bloquea lo que escribe una persona y marca lo que calcula el core."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        Almacen = cls.env['stock.warehouse']
        cls.central = Almacen.create({'name': 'Central tope', 'code': 'TPC'})
        cls.tienda = Almacen.create({'name': 'Tienda tope', 'code': 'TPT',
                                     'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        cls.producto = cls.env['product.product'].create({
            'name': 'Producto tope', 'type': 'product',
            'route_ids': [(6, 0, cls.tienda.resupply_route_ids.ids)]})
        cls.env['ir.config_parameter'].sudo().set_param(PARAM_TOPE_GLOBAL, '1000')
        cls.Orderpoint = cls.env['stock.warehouse.orderpoint']

    def _vals(self, **extra):
        vals = {'product_id': self.producto.id, 'warehouse_id': self.tienda.id,
                'location_id': self.tienda.lot_stock_id.id, 'trigger': 'manual',
                'product_min_qty': 10, 'product_max_qty': 20}
        vals.update(extra)
        return vals

    def test_el_maximo_por_encima_del_tope_se_rechaza(self):
        with self.assertRaises(ValidationError):
            self.Orderpoint.create(self._vals(product_max_qty=1500))

    def test_el_minimo_por_encima_del_tope_se_rechaza(self):
        with self.assertRaises(ValidationError):
            self.Orderpoint.create(self._vals(product_min_qty=1200,
                                              product_max_qty=1200))

    def test_debajo_del_tope_pasa(self):
        regla = self.Orderpoint.create(self._vals(product_max_qty=999))
        self.assertEqual(regla.product_max_qty, 999)

    def test_tope_en_cero_no_controla_nada(self):
        self.env['ir.config_parameter'].sudo().set_param(PARAM_TOPE_GLOBAL, '0')
        regla = self.Orderpoint.create(self._vals(product_max_qty=9999999))
        self.assertEqual(regla.product_max_qty, 9999999,
                         "con el tope desactivado no se controla nada")

    def test_la_demanda_por_encima_del_tope_se_marca_pero_no_se_bloquea(self):
        """qty_to_order lo calcula el core sobre el stock: se marca, no se corta."""
        regla = self.Orderpoint.create(self._vals())
        regla.qty_to_order = 5000
        self.assertTrue(regla.forum_demanda_sospechosa,
                        "5.000 con tope 1.000 es demanda sospechosa")
        encontradas = self.Orderpoint.search([('forum_demanda_sospechosa', '=', True)])
        self.assertIn(regla, encontradas, "el filtro tiene que encontrarla")

    def test_el_filtro_negado_deja_afuera_a_las_sospechosas(self):
        regla = self.Orderpoint.create(self._vals())
        regla.qty_to_order = 5000
        sanas = self.Orderpoint.search([('forum_demanda_sospechosa', '=', False)])
        self.assertNotIn(regla, sanas)

    def test_el_tope_del_producto_manda_sobre_el_global(self):
        """Es lo que ataja las bolsas: tope propio chico, tope general alto."""
        Plantilla = self.env['product.template']
        if 'forum_qty_tope' not in Plantilla._fields:
            self.skipTest("pos_forum_qty_tope no está instalado en esta base")
        self.producto.product_tmpl_id.forum_qty_tope = 50
        with self.assertRaises(ValidationError):
            self.Orderpoint.create(self._vals(product_max_qty=100))


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestGruposDeReposicion(TransactionCase):
    """0.9 — la sucursal mira y ajusta; ordenar es de central."""

    def test_la_escalera_de_grupos(self):
        central = self.env.ref('forum_reorder_origin.group_reposicion_central')
        sucursal = self.env.ref('forum_reorder_origin.group_reposicion_sucursal')
        masiva = self.env.ref('forum_reorder_origin.group_reposicion_masiva')
        self.assertIn(sucursal, central.implied_ids,
                      "central tiene que implicar sucursal")
        self.assertIn(masiva, central.implied_ids,
                      "central repone en segundo plano")
        self.assertNotIn(central, sucursal.implied_ids,
                         "sucursal no puede implicar central")

    def test_un_usuario_de_sucursal_no_ve_ordenar(self):
        sucursal = self.env.ref('forum_reorder_origin.group_reposicion_sucursal')
        central = self.env.ref('forum_reorder_origin.group_reposicion_central')
        usuario = self.env['res.users'].create({
            'name': 'Usuario sucursal fase0', 'login': 'fase0_sucursal',
            'groups_id': [(6, 0, sucursal.ids)]})
        self.assertFalse(usuario.has_group('forum_reorder_origin.group_reposicion_central'))
        arch = self.env['stock.warehouse.orderpoint'].with_user(usuario).get_view(
            self.env.ref('stock.view_warehouse_orderpoint_tree_editable').id, 'tree')['arch']
        self.assertNotIn('action_replenish', arch,
                         "el botón Ordenar no tiene que llegarle a la sucursal")
        usuario.groups_id = [(6, 0, central.ids)]
        arch = self.env['stock.warehouse.orderpoint'].with_user(usuario).get_view(
            self.env.ref('stock.view_warehouse_orderpoint_tree_editable').id, 'tree')['arch']
        self.assertIn('action_replenish', arch,
                      "a central sí")
