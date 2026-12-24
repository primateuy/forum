from datetime import datetime, timedelta
from unittest.mock import patch

import pytz

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.forum_recepcion_tienda.hooks import NOMBRE_TIPO_RECEPCION, post_init_hook
from odoo.addons.forum_recepcion_tienda.models.stock_picking import StockPicking

RUTA = 'odoo.addons.forum_recepcion_tienda.models.stock_picking.StockPicking'


@tagged('post_install', '-at_install')
class TestAutoconfirmarRecepciones(TransactionCase):
    """Ticket 3874: la recepción en tienda se confirma sola a los 10 días del envío."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.Picking = cls.env['stock.picking']
        cls.Quant = cls.env['stock.quant']
        cls.deposito = cls.env.ref('stock.warehouse0')
        cls.ubic_deposito = cls.deposito.lot_stock_id
        cls.transito = cls.env['stock.location'].create({
            'name': 'Tránsito a Tienda Prueba', 'usage': 'internal',
            'location_id': cls.deposito.view_location_id.id,
        })
        cls.tienda = cls.env['stock.warehouse'].create({'name': 'TIENDA PRUEBA 3874', 'code': 'T3874'})
        cls.ubic_tienda = cls.tienda.lot_stock_id
        # tipo propio con «preguntar» por el parcial: el de la base puede estar en «siempre»
        cls.tipo_envio = cls.deposito.int_type_id.copy({
            'name': 'Envío a tienda prueba 3874', 'sequence_code': 'T3874-OUT', 'create_backorder': 'ask',
        })
        cls.tipo_recepcion = cls.env['stock.picking.type'].create({
            'name': 'Recepcion prueba 3874', 'code': 'incoming', 'sequence_code': 'T3874-IN',
            'warehouse_id': cls.tienda.id,
            'default_location_src_id': cls.transito.id,
            'default_location_dest_id': cls.ubic_tienda.id,
            'forum_autoconfirmar_recepcion': True,
        })
        cls.producto_a = cls._producto('Remera 3874')
        cls.producto_b = cls._producto('Short 3874')
        for producto in (cls.producto_a, cls.producto_b):
            cls.Quant._update_available_quantity(producto, cls.ubic_deposito, 1000)

    @classmethod
    def _producto(cls, nombre):
        return cls.env['product.product'].create({'name': nombre, 'type': 'product'})

    # ------------------------------------------------------------------ armado

    def _envio(self, lineas, dias_atras=12, cerrar_saldo=True):
        """Envío del depósito a Tránsito y su recepción en la tienda, encadenados.

        :param lineas: lista de (producto, pedido, enviado).
        :param cerrar_saldo: True cancela en el depósito lo que no se mandó; False lo deja en
            un envío pendiente (el depósito todavía lo puede mandar).
        """
        envio = self.Picking.create({
            'picking_type_id': self.tipo_envio.id,
            'location_id': self.ubic_deposito.id, 'location_dest_id': self.transito.id,
        })
        recepcion = self.Picking.create({
            'picking_type_id': self.tipo_recepcion.id,
            'location_id': self.transito.id, 'location_dest_id': self.ubic_tienda.id,
        })
        for producto, pedido, _enviado in lineas:
            origen = self.env['stock.move'].create({
                'name': producto.name, 'product_id': producto.id, 'product_uom_qty': pedido,
                'product_uom': producto.uom_id.id, 'picking_id': envio.id,
                'location_id': self.ubic_deposito.id, 'location_dest_id': self.transito.id,
            })
            self.env['stock.move'].create({
                'name': producto.name, 'product_id': producto.id, 'product_uom_qty': pedido,
                'product_uom': producto.uom_id.id, 'picking_id': recepcion.id,
                'location_id': self.transito.id, 'location_dest_id': self.ubic_tienda.id,
                'procure_method': 'make_to_order', 'move_orig_ids': [(4, origen.id)],
            })
        envio.action_confirm()
        recepcion.action_confirm()
        envio.action_assign()
        enviados = {producto: enviado for producto, _pedido, enviado in lineas}
        for move in envio.move_ids:
            move.quantity = enviados[move.product_id]
            move.picked = True
        ctx = {'skip_backorder': True, 'skip_sms': True}
        if cerrar_saldo:
            ctx['picking_ids_not_to_backorder'] = envio.ids
        envio.with_context(**ctx).button_validate()
        self.assertEqual(envio.state, 'done')
        fecha = fields.Datetime.now() - timedelta(days=dias_atras)
        envio.move_ids.filtered(lambda m: m.state == 'done').write({'date': fecha})
        self.assertEqual(recepcion.state, 'assigned')
        return envio, recepcion

    def _en_tienda(self, producto):
        return self.Quant._get_available_quantity(producto, self.ubic_tienda, allow_negative=True)

    def _correr(self, **kw):
        return self.Picking._forum_autoconfirmar_recepciones(confirmar=False, **kw)

    # ------------------------------------------------------------------ plazo

    def test_con_10_dias_se_confirma_y_con_9_no(self):
        _e, vieja = self._envio([(self.producto_a, 5, 5)], dias_atras=10)
        _e, nueva = self._envio([(self.producto_b, 4, 4)], dias_atras=9)
        estado, resultados = self._correr()
        self.assertEqual(estado, 'completa')
        self.assertEqual([r['recepcion'] for r in resultados], [vieja.name])
        self.assertEqual(vieja.state, 'done')
        self.assertEqual(nueva.state, 'assigned')
        self.assertEqual(self._en_tienda(self.producto_a), 5)
        self.assertIn('Confirmada automáticamente', vieja.message_ids[0].body)

    def test_varios_envios_usa_la_fecha_del_ultimo(self):
        envio, recepcion = self._envio([(self.producto_a, 5, 5), (self.producto_b, 3, 3)], dias_atras=20)
        # el segundo producto salió del depósito hace 5 días: la recepción todavía no vence
        envio.move_ids.filtered(lambda m: m.product_id == self.producto_b).write(
            {'date': fields.Datetime.now() - timedelta(days=5)})
        self.assertFalse(self.Picking._forum_recepciones_vencidas() & recepcion)
        self.assertTrue(self.Picking._forum_recepciones_vencidas(dias=5) & recepcion)

    def test_sin_envio_hecho_no_se_toca(self):
        recepcion = self.Picking.create({
            'picking_type_id': self.tipo_recepcion.id,
            'location_id': self.transito.id, 'location_dest_id': self.ubic_tienda.id,
            'move_ids': [(0, 0, {
                'name': 'x', 'product_id': self.producto_a.id, 'product_uom_qty': 2,
                'product_uom': self.producto_a.uom_id.id,
                'location_id': self.transito.id, 'location_dest_id': self.ubic_tienda.id,
            })],
        })
        recepcion.action_confirm()
        recepcion.write({'scheduled_date': fields.Datetime.now() - timedelta(days=60)})
        self.assertFalse(self.Picking._forum_recepciones_vencidas(dias=0) & recepcion)

    # ------------------------------------------------------------------ lo que no llegó

    def test_envio_cerrado_cancela_el_saldo(self):
        _e, recepcion = self._envio([(self.producto_a, 10, 6)], cerrar_saldo=True)
        _estado, (resultado,) = self._correr()
        self.assertEqual(resultado['estado'], 'confirmada')
        self.assertEqual((resultado['recibidas'], resultado['canceladas'], resultado['pendientes']), (6, 4, 0))
        self.assertEqual(recepcion.state, 'done')
        self.assertFalse(recepcion.backorder_ids, 'el saldo se cancela, no va a una recepción nueva')
        self.assertEqual(self._en_tienda(self.producto_a), 6)

    def test_envio_abierto_deja_el_saldo_pendiente(self):
        _e, recepcion = self._envio([(self.producto_a, 10, 6)], cerrar_saldo=False)
        _estado, (resultado,) = self._correr()
        self.assertEqual((resultado['recibidas'], resultado['canceladas'], resultado['pendientes']), (6, 0, 4))
        self.assertEqual(recepcion.state, 'done')
        pendiente = recepcion.backorder_ids
        self.assertEqual(len(pendiente), 1)
        self.assertNotIn(pendiente.state, ('done', 'cancel'))
        self.assertEqual(sum(pendiente.move_ids.mapped('product_uom_qty')), 4)
        self.assertEqual(resultado['pendiente_en'], pendiente.name)

    def test_linea_sin_envio_de_origen_se_cancela(self):
        """Una línea que el depósito no tiene en ningún envío no va a llegar: se cancela."""
        _e, recepcion = self._envio([(self.producto_a, 5, 5)], cerrar_saldo=True)
        suelta = self.env['stock.move'].create({
            'name': 'bolsas', 'product_id': self.producto_b.id, 'product_uom_qty': 800,
            'product_uom': self.producto_b.uom_id.id, 'picking_id': recepcion.id,
            'location_id': self.transito.id, 'location_dest_id': self.ubic_tienda.id,
        })
        suelta._action_confirm()
        self.assertEqual(recepcion.state, 'assigned')
        _estado, (resultado,) = self._correr()
        self.assertEqual((resultado['recibidas'], resultado['canceladas'], resultado['pendientes']), (5, 800, 0))
        self.assertEqual(recepcion.state, 'done')
        self.assertEqual(suelta.state, 'cancel')
        self.assertFalse(recepcion.backorder_ids.filtered(lambda p: p.state != 'cancel'))

    def test_mezcla_cancela_lo_cerrado_y_deja_lo_abierto(self):
        """Un producto con el envío cerrado y otro con el envío abierto, en la misma recepción."""
        _e1, r1 = self._envio([(self.producto_a, 10, 6)], cerrar_saldo=True)
        _e2, r2 = self._envio([(self.producto_b, 8, 5)], cerrar_saldo=False)
        # se juntan en una sola recepción
        r2.move_ids.write({'picking_id': r1.id})
        r2.action_cancel()
        _estado, resultados = self._correr()
        resultado = next(r for r in resultados if r['recepcion'] == r1.name)
        self.assertEqual((resultado['recibidas'], resultado['canceladas'], resultado['pendientes']), (11, 4, 3))
        pendiente = r1.backorder_ids.filtered(lambda p: p.state != 'cancel')
        movs = pendiente.move_ids.filtered(lambda m: m.state != 'cancel')
        self.assertEqual(movs.product_id, self.producto_b)
        self.assertEqual(sum(movs.mapped('product_uom_qty')), 3)

    # ------------------------------------------------------------------ efectos

    def test_no_sale_correo_ni_sms(self):
        self._envio([(self.producto_a, 5, 5)])
        self.env.user.partner_id.email = 'prueba3874@example.com'
        correos = self.env['mail.mail'].search_count([])
        sms = self.env['sms.sms'].search_count([]) if 'sms.sms' in self.env else 0
        self._correr()
        self.assertEqual(self.env['mail.mail'].search_count([]), correos)
        if 'sms.sms' in self.env:
            self.assertEqual(self.env['sms.sms'].search_count([]), sms)

    def test_si_una_falla_las_demas_se_confirman(self):
        _e, mala = self._envio([(self.producto_a, 5, 5)], dias_atras=15)
        _e, buena = self._envio([(self.producto_b, 4, 4)], dias_atras=12)
        original = StockPicking._forum_autoconfirmar

        def falla_la_mala(picking, dias=None):
            if picking == mala:
                picking.move_ids.write({'description_picking': 'tocado antes de fallar'})
                raise ValueError('falla de prueba')
            return original(picking, dias=dias)

        with patch.object(StockPicking, '_forum_autoconfirmar', autospec=True, side_effect=falla_la_mala):
            _estado, resultados = self._correr()
        estados = {r['recepcion']: r['estado'] for r in resultados}
        self.assertEqual(estados, {mala.name: 'error', buena.name: 'confirmada'})
        self.assertEqual(mala.state, 'assigned')
        self.assertFalse(any(mala.move_ids.mapped('description_picking')), 'lo de la fallida se deshace')
        self.assertIn('No se pudo confirmar', mala.message_ids[0].body)
        self.assertEqual(buena.state, 'done')

    def test_tipo_con_cfe_o_wis_no_se_confirma(self):
        _e, recepcion = self._envio([(self.producto_a, 5, 5)])
        with patch('odoo.addons.stock.models.stock_picking.Picking.button_validate') as validar, \
                patch('odoo.addons.forum_recepcion_tienda.models.stock_picking_type.'
                      'StockPickingType._forum_tipo_excluido', return_value=True):
            _estado, (resultado,) = self._correr()
        self.assertEqual(resultado['estado'], 'error')
        validar.assert_not_called()
        self.assertEqual(recepcion.state, 'assigned')

    # ------------------------------------------------------------------ corrida

    def test_con_el_candado_tomado_no_hace_nada(self):
        self._envio([(self.producto_a, 5, 5)])
        with patch(RUTA + '._forum_tomar_candado', return_value=False):
            self.assertEqual(self._correr(), ('ocupado', []))

    def test_corta_por_tiempo_y_sigue(self):
        _e, r1 = self._envio([(self.producto_a, 5, 5)], dias_atras=15)
        _e, r2 = self._envio([(self.producto_b, 4, 4)], dias_atras=12)
        llamadas = []

        def reloj():
            # la primera recepción termina en el segundo 0; al ir por la segunda ya pasaron 100
            llamadas.append(1)
            return 0 if len(llamadas) <= 4 else 100

        with patch('odoo.addons.forum_recepcion_tienda.models.stock_picking._reloj', side_effect=reloj):
            estado, resultados = self._correr(segundos=50)
        self.assertEqual(estado, 'sigue')
        self.assertEqual([r['recepcion'] for r in resultados], [r1.name])
        self.assertEqual(r2.state, 'assigned')
        estado, resultados = self._correr()
        self.assertEqual((estado, [r['recepcion'] for r in resultados]), ('completa', [r2.name]))

    def test_filtra_por_tienda(self):
        _e, recepcion = self._envio([(self.producto_a, 5, 5)])
        self.assertFalse(self.Picking._forum_recepciones_vencidas(almacen_ids=self.deposito.ids) & recepcion)
        self.assertTrue(self.Picking._forum_recepciones_vencidas(almacen_ids=self.tienda.ids) & recepcion)

    def test_ventana_nocturna(self):
        uy = pytz.timezone('America/Montevideo')

        def a_las(hora):
            return uy.localize(datetime(2026, 12, 24, hora, 30)).astimezone(pytz.utc)

        self.assertTrue(self.Picking._forum_en_ventana_nocturna(a_las(1)))
        self.assertTrue(self.Picking._forum_en_ventana_nocturna(a_las(23)))
        self.assertFalse(self.Picking._forum_en_ventana_nocturna(a_las(7)))
        self.assertFalse(self.Picking._forum_en_ventana_nocturna(a_las(15)))

    def test_cron_fuera_de_horario_no_corre(self):
        _e, recepcion = self._envio([(self.producto_a, 5, 5)])
        with patch(RUTA + '._forum_en_ventana_nocturna', return_value=False):
            self.assertEqual(self.Picking._cron_forum_autoconfirmar_recepciones(), 'fuera_de_horario')
        self.assertEqual(recepcion.state, 'assigned')

    def test_cron_queda_apagado_y_no_se_apaga_solo(self):
        cron = self.env.ref('forum_recepcion_tienda.ir_cron_autoconfirmar_recepciones')
        self.assertEqual(cron.numbercall, -1)
        self.assertFalse(cron.active, 'se prende a mano después de la regularización')
        self.assertEqual((cron.interval_number, cron.interval_type), (1, 'days'))
        self.assertEqual(cron.nextcall.strftime('%H:%M'), '04:00')

    # ------------------------------------------------------------------ instalación

    def test_el_hook_marca_los_tipos_por_nombre(self):
        tipo = self.env['stock.picking.type'].create({
            'name': NOMBRE_TIPO_RECEPCION, 'code': 'incoming', 'sequence_code': 'T3874-B',
            'warehouse_id': self.tienda.id,
        })
        otro = self.env['stock.picking.type'].create({
            'name': 'Otra recepción', 'code': 'incoming', 'sequence_code': 'T3874-C',
            'warehouse_id': self.tienda.id,
        })
        post_init_hook(self.env)
        self.assertTrue(tipo.forum_autoconfirmar_recepcion)
        self.assertFalse(otro.forum_autoconfirmar_recepcion)
