# -*- coding: utf-8 -*-
"""La reposición en segundo plano no manda a WIS una operación a mitad de armado.

Producción, 05 al 24-11-2026: las tandas de un mismo proceso suman líneas a la misma operación
(un grupo por proceso) y la cola de WIS la mandaba con las tandas ya grabadas; las líneas que
llegaban después no le llegaban nunca a WIS (1.213 pedidos, 7.255 líneas).

Sólo corre con integracion_wis instalado: sin WIS no hay cola y no hay nada que retener.
"""
import json
import unittest
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from ..models import reposicion_proceso
from ..models.reposicion_proceso import PARAM_UMBRAL


@tagged('post_install', '-at_install', 'forum_reposicion', 'forum_reposicion_wis')
class TestReposicionRetieneWIS(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'wis.picking.cola' not in cls.env:
            raise unittest.SkipTest("integracion_wis no está instalado")
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        config = cls.env['integracion_wis.integracion_wis'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        if not config:
            config = cls.env['integracion_wis.integracion_wis'].create({
                'client_id': 'test', 'client_secret': 'test', 'empresa_id': 1,
                'url_access_token': 'https://example.invalid/token',
                'apiLink': 'https://example.invalid/api',
                'company_id': cls.env.company.id,
            })
        config.write({'comunicacion_activa': True, 'pausa_hasta': False, 'pausa_fallos': 0})

        Almacen = cls.env['stock.warehouse']
        cls.almacen = Almacen.create({'name': 'Sucursal reposición WIS', 'code': 'RWS'})
        cls.central = Almacen.create({'name': 'Central reposición WIS', 'code': 'RWC'})
        cls.tipo = cls.almacen.int_type_id
        cls.tipo.write({
            'integracion_wms': True, 'estado_disparo_wis': 'confirmed',
            'tipo_pedido_wis': 'REP', 'reservation_method': 'manual',
        })
        ruta = cls.env['stock.route'].create({
            'name': 'Abastecer sucursal WIS test', 'product_selectable': True,
            'supplier_wh_id': cls.central.id, 'supplied_wh_id': cls.almacen.id,
            'rule_ids': [(0, 0, {
                'name': 'Central → sucursal WIS test', 'action': 'pull',
                'procure_method': 'make_to_stock',
                'location_src_id': cls.central.lot_stock_id.id,
                'location_dest_id': cls.almacen.lot_stock_id.id,
                'picking_type_id': cls.tipo.id,
            })]})
        cls.productos = cls.env['product.product']
        for i in (1, 2):
            producto = cls.env['product.product'].create({
                'name': 'Reposición WIS %s' % i, 'type': 'product',
                'route_ids': [(6, 0, ruta.ids)]})
            producto.with_context(_avoid_wms=True).codigo_unico = 'PRD-TEST-REPWIS-%s' % i
            cls.env['stock.quant']._update_available_quantity(
                producto, cls.central.lot_stock_id, 100)
            cls.productos |= producto
        cls.reglas = cls.env['stock.warehouse.orderpoint'].create([{
            'product_id': p.id, 'location_id': cls.almacen.lot_stock_id.id,
            'warehouse_id': cls.almacen.id, 'trigger': 'manual', 'route_id': ruta.id,
            'product_min_qty': 5, 'product_max_qty': 10,
        } for p in cls.productos])
        cls.env['ir.config_parameter'].sudo().set_param(PARAM_UMBRAL, '1')
        cls.Proceso = cls.env['forum.reposicion.proceso']
        cls.Cola = cls.env['wis.picking.cola']

    def _enviar_wis(self):
        return patch.object(type(self.env['stock.picking']), 'enviarWS', autospec=True,
                            return_value={'numeroInterfaz': 1})

    def _proceso(self):
        previos = self.Proceso.search([]).ids
        with patch.object(reposicion_proceso, 'SUBLOTE', 1):  # una regla por tanda
            self.reglas.action_replenish()
        return self.Proceso.search([('id', 'not in', previos)])

    def _tanda(self, proceso):
        with patch.object(reposicion_proceso, 'SUBLOTE', 1):
            return proceso._procesar_sublote()

    def test_no_sale_a_wis_hasta_que_el_proceso_termina(self):
        proceso = self._proceso()
        self.assertTrue(self._tanda(proceso))
        picking = proceso.picking_ids
        self.assertEqual(len(picking), 1)
        entrada = self.Cola.search([('picking_id', '=', picking.id)])
        self.assertTrue(entrada.retenida, "a mitad del proceso la operación queda retenida")
        with self._enviar_wis() as enviar:
            self.Cola._cron_procesar()
        enviar.assert_not_called()

        self.assertTrue(self._tanda(proceso))
        self.assertEqual(proceso.picking_ids, picking, "la segunda tanda suma a la misma")
        self.assertEqual(len(picking.move_ids), 2)
        self.assertTrue(entrada.retenida)

        self.assertFalse(self._tanda(proceso))  # no quedan reglas: termina
        self.assertEqual(proceso.state, 'hecho')
        self.assertFalse(entrada.retenida)
        self.assertIn('liberadas para enviar a WIS', proceso.log)
        with self._enviar_wis() as enviar:
            self.Cola._cron_procesar()
        enviar.assert_called_once()
        self.assertEqual(entrada.estado, 'enviado')
        self.assertEqual(set(json.loads(entrada.lineas_enviadas)),
                         {str(m.id) for m in picking.move_ids},
                         "sale con las líneas de las dos tandas")

    def test_cancelar_libera_lo_ya_repuesto(self):
        proceso = self._proceso()
        self._tanda(proceso)
        entrada = self.Cola.search([('picking_id', 'in', proceso.picking_ids.ids)])
        self.assertTrue(entrada.retenida)
        proceso.action_cancelar()
        self.assertFalse(entrada.retenida)
