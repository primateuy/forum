from datetime import date, datetime
from unittest.mock import patch

from freezegun import freeze_time

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.stock.models.stock_picking import Picking


@tagged("post_install", "-at_install")
class TestValidarEntregasFranquicia(TransactionCase):
    """Las entregas automáticas de franquicia no pueden quedar en «Listo» por un asistente."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.company.id), ("delivery_steps", "=", "ship_only")], limit=1
        )
        cls.stock = cls.warehouse.lot_stock_id
        cls.categ = cls.env["product.category"].create({
            "name": "Test franquicia FIFO",
            "property_cost_method": "fifo",
            "property_valuation": "real_time",
        })
        cls.product = cls.env["product.product"].create({
            "name": "Producto test franquicia",
            "detailed_type": "product",
            "categ_id": cls.categ.id,
            "standard_price": 10.0,
            "list_price": 100.0,
        })
        cls.partner = cls.env["res.partner"].create({"name": "Franquicia test", "phone": "099000000"})

    def _pedido(self, cantidad, fecha=None):
        vals = {
            "partner_id": self.partner.id,
            "company_id": self.company.id,
            "warehouse_id": self.warehouse.id,
            "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": cantidad, "price_unit": 100.0})],
        }
        if fecha:
            vals["date_order"] = fecha
        order = self.env["sale.order"].create(vals)
        order.action_confirm()
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        return order, picking

    def _stock(self, cantidad):
        self.env["stock.quant"]._update_available_quantity(self.product, self.stock, cantidad)

    def _simular_sms(self):
        # stock_sms no muestra su asistente en modo test; se fuerza para reproducir el de prod.
        return patch.object(type(self.env["stock.picking"]), "_check_warn_sms", lambda pickings: pickings)

    def test_el_asistente_de_sms_trababa_la_entrega(self):
        """Sin el arreglo, button_validate devuelve el asistente y la entrega no se valida."""
        self._stock(5)
        _order, picking = self._pedido(2)
        with self._simular_sms():
            picking.move_ids.quantity = 2
            res = picking.button_validate()
        self.assertEqual(res.get("res_model"), "confirm.stock.sms")
        self.assertEqual(picking.state, "assigned")

    def test_valida_con_asistente_de_sms_activo(self):
        self._stock(5)
        order, picking = self._pedido(2)
        with self._simular_sms():
            order.auto_validate_pickings()
        self.assertEqual(picking.state, "done")

    def test_sin_stock_valida_y_queda_negativo(self):
        order, picking = self._pedido(3)
        self.assertEqual(picking.state, "confirmed")
        with self._simular_sms():
            order.auto_validate_pickings()
        self.assertEqual(picking.state, "done")
        self.assertEqual(self.product.with_context(location=self.stock.id).qty_available, -3)

    def test_cantidad_corregida_sin_entrega_parcial(self):
        self._stock(10)
        order, picking = self._pedido(5)
        fallidas = picking._franquicia_validar_entrega(cantidades={picking.move_ids.id: 1})
        self.assertFalse(fallidas)
        self.assertEqual(picking.state, "done")
        self.assertEqual(picking.move_ids.filtered(lambda m: m.state == "done").quantity, 1)
        self.assertFalse(order.picking_ids - picking, "no tiene que crear entrega parcial")

    def test_cantidad_corregida_a_cero_cancela(self):
        self._stock(10)
        _order, picking = self._pedido(5)
        picking._franquicia_validar_entrega(cantidades={picking.move_ids.id: 0})
        self.assertEqual(picking.state, "cancel")

    def test_fecha_contable_del_pedido(self):
        self._stock(5)
        _order, picking = self._pedido(2)
        picking._franquicia_validar_entrega(fecha_contable=date(2026, 10, 15))
        asientos = picking.move_ids.stock_valuation_layer_ids.account_move_id
        self.assertTrue(asientos, "la categoría es tiempo real: tiene que haber asiento")
        self.assertEqual(set(asientos.mapped("date")), {date(2026, 10, 15)})

    def test_fecha_contable_en_hora_de_uruguay(self):
        """Ticket 3859: una venta del 21/12 a las 22:00 de Uruguay (01:00 UTC del 22) va al 21."""
        self._stock(5)
        order, picking = self._pedido(2)
        order.date_order = datetime(2026, 12, 22, 1, 0)  # confirmar pisa date_order con «ahora»
        self.assertEqual(picking._franquicia_fecha_contable(), date(2026, 12, 21))
        cron = self.env["stock.picking"].with_context(tz="UTC")
        with patch.object(
            type(cron), "_franquicia_dominio_pendientes", lambda self_: [("id", "=", picking.id)]
        ):
            cron._cron_validar_entregas_franquicia(commit=False)
        self.assertEqual(picking.state, "done")
        asientos = picking.move_ids.stock_valuation_layer_ids.account_move_id
        self.assertEqual(set(asientos.mapped("date")), {date(2026, 12, 21)})

    def test_una_falla_no_corta_las_demas(self):
        self._stock(10)
        _o1, p1 = self._pedido(1)
        _o2, p2 = self._pedido(1)

        original = Picking.button_validate

        def falla_p1(pickings):
            if p1 in pickings:
                raise ValueError("falla simulada")
            return original(pickings)

        with patch.object(Picking, "button_validate", falla_p1):
            fallidas = (p1 | p2)._franquicia_validar_entrega()
        self.assertEqual(fallidas, p1)
        self.assertEqual(p2.state, "done")
        self.assertNotEqual(p1.state, "done")
        self.assertIn("falla simulada", p1.message_ids[:1].body)

    def test_cron_instalado_apagado_y_sin_numbercall(self):
        cron = self.env.ref("pos_sale_order_sync.ir_cron_validar_entregas_franquicia")
        self.assertFalse(cron.active)
        self.assertEqual(cron.numbercall, -1)

    def test_venta_de_franquicia_difiere_el_recalculo_de_reglas(self):
        """Ticket 3836: el cobro no recalcula reglas de reabastecimiento; las deja en la cola."""
        contextos = []

        class Corte(Exception):
            pass

        def crear(modelo, vals_list):
            contextos.append(dict(modelo.env.context))
            raise Corte()

        orden = self.env["pos.order"].new({
            "company_id": self.company.id,
            "lines": [(0, 0, {"product_id": self.product.id, "qty": 1, "price_unit": 100.0})],
        })
        with patch.object(type(self.env["sale.order"]), "create", crear), \
                self.assertRaises(Corte):
            orden.create_sale_order_from_pos()
        self.assertTrue(contextos[0].get("reorden_diferir_siempre"))

    # --- Recepciones por cambio o devolución (ticket 3859) ---

    def _pedido_lineas(self, lineas):
        """Pedido confirmado como el que arma el POS: ``lineas`` = [(producto, cantidad)]."""
        salida = self.warehouse.out_type_id
        if not salida.return_picking_type_id:
            salida.return_picking_type_id = self.warehouse.in_type_id
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "company_id": self.company.id,
            "warehouse_id": self.warehouse.id,
            "order_line": [
                (0, 0, {"product_id": producto.id, "product_uom_qty": cantidad, "price_unit": 100.0})
                for producto, cantidad in lineas
            ],
        })
        order.action_confirm()
        return order

    def _cambio(self):
        """El cliente se lleva 2 de un producto y devuelve 1 de otro."""
        devuelto = self.env["product.product"].create({
            "name": "Producto devuelto",
            "detailed_type": "product",
            "categ_id": self.categ.id,
            "standard_price": 10.0,
        })
        order = self._pedido_lineas([(self.product, 2), (devuelto, -1)])
        entrega = order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        recepcion = order.picking_ids.filtered(lambda p: p.picking_type_code == "incoming")
        self.assertEqual((len(entrega), len(recepcion)), (1, 1))
        self.assertEqual(recepcion.location_id.usage, "customer")
        return order, entrega, recepcion, devuelto

    def _en_stock(self, producto):
        return producto.with_context(location=self.stock.id).qty_available

    def _fechas_asientos(self, picking):
        asientos = picking.move_ids.stock_valuation_layer_ids.account_move_id
        self.assertTrue(asientos, "la categoría es tiempo real: tiene que haber asiento")
        return set(asientos.mapped("date"))

    def _ticket(self, order):
        """Ticket del POS vinculado al pedido, como lo deja ``create_sale_order_from_pos``."""
        config = self.env["pos.config"].create({"name": "Test franquicia 3859"})
        session = self.env["pos.session"].create({"config_id": config.id, "user_id": self.env.uid})
        return self.env["pos.order"].create({
            "session_id": session.id,
            "company_id": self.company.id,
            "pricelist_id": config.pricelist_id.id,
            "amount_tax": 0, "amount_total": 0, "amount_paid": 0, "amount_return": 0,
            "sale_order_id": order.id,
        })

    def test_cambio_valida_entrega_y_recepcion(self):
        self._stock(5)
        order, entrega, recepcion, devuelto = self._cambio()
        order.auto_validate_pickings()
        self.assertEqual((entrega.state, recepcion.state), ("done", "done"))
        self.assertEqual(self._en_stock(self.product), 3)
        self.assertEqual(self._en_stock(devuelto), 1)
        self.assertEqual(order.order_line.mapped("qty_delivered"), [2, -1])

    def test_devolucion_sola_valida_la_recepcion(self):
        order = self._pedido_lineas([(self.product, -1)])
        recepcion = order.picking_ids
        self.assertEqual(recepcion.picking_type_code, "incoming")
        order.auto_validate_pickings()
        self.assertEqual(recepcion.state, "done")
        self.assertEqual(self._en_stock(self.product), 1)

    def test_cron_recepcion_nocturna_en_el_dia_de_la_venta(self):
        """El cron toma la recepción pendiente con el dominio real, y la fecha es la de Uruguay."""
        order = self._pedido_lineas([(self.product, -1)])
        self._ticket(order)
        order.date_order = datetime(2026, 12, 22, 1, 0)  # 22:00 del 21 en Uruguay
        recepcion = order.picking_ids
        cron = self.env["stock.picking"].with_context(tz="UTC")
        dominio = cron._franquicia_dominio_pendientes() + [("sale_id", "=", order.id)]
        with patch.object(type(cron), "_franquicia_dominio_pendientes", lambda self_: dominio):
            self.assertEqual(cron._cron_validar_entregas_franquicia(commit=False), (1, 0))
            self.assertEqual(cron._cron_validar_entregas_franquicia(commit=False), (0, 0))
        self.assertEqual(recepcion.state, "done")
        self.assertEqual(self._fechas_asientos(recepcion), {date(2026, 12, 21)})

    def test_recepcion_del_deposito_no_se_valida_sola(self):
        """Ni el cron ni la venta tocan una recepción que no viene del cliente."""
        order, entrega, recepcion, _devuelto = self._cambio()
        self._ticket(order)
        deposito = self.env["stock.picking"].create({
            "picking_type_id": self.warehouse.in_type_id.id,
            "location_id": self.env.ref("stock.stock_location_suppliers").id,
            "location_dest_id": self.stock.id,
            "group_id": order.procurement_group_id.id,
            "move_ids": [(0, 0, {
                "name": "Del depósito",
                "product_id": self.product.id,
                "product_uom_qty": 4,
                "location_id": self.env.ref("stock.stock_location_suppliers").id,
                "location_dest_id": self.stock.id,
                "group_id": order.procurement_group_id.id,
            })],
        })
        deposito.action_confirm()
        self.assertEqual((deposito.sale_id, deposito.state), (order, "assigned"))
        self.assertIn(deposito, order.picking_ids)
        Picking_ = self.env["stock.picking"]
        pendientes = Picking_.search(
            Picking_._franquicia_dominio_pendientes() + [("sale_id", "=", order.id)]
        )
        self.assertEqual(pendientes, entrega | recepcion)
        order.auto_validate_pickings()
        self.assertEqual((entrega.state, recepcion.state), ("done", "done"))
        self.assertEqual(deposito.state, "assigned")

    def test_venta_nocturna_fecha_de_uruguay_sin_importar_el_usuario(self):
        """Al vender a las 22:00, entrega y recepción van a ese día aunque el usuario esté en UTC."""
        with freeze_time("2026-12-22 01:00:00"):
            order, entrega, recepcion, _devuelto = self._cambio()
            order.with_context(tz="UTC").auto_validate_pickings()
        self.assertEqual(self._fechas_asientos(entrega), {date(2026, 12, 21)})
        self.assertEqual(self._fechas_asientos(recepcion), {date(2026, 12, 21)})

    def _probar_choque(self, choca):
        """Una operación choca en la base (transacción abortada de verdad); la otra queda hecha."""
        order, entrega, recepcion, _devuelto = self._cambio()
        con_choque, sana = (entrega, recepcion) if choca == "entrega" else (recepcion, entrega)
        original = Picking.button_validate

        def validar(pickings):
            if con_choque in pickings:
                pickings.env.cr.execute("SELECT 1/0")
            return original(pickings)

        with patch.object(Picking, "button_validate", validar), \
                mute_logger("odoo.sql_db", "odoo.addons.pos_sale_order_sync.models.stock_picking"):
            order.auto_validate_pickings()  # no corta el cobro
        self.assertEqual(sana.state, "done")
        self.assertIn(con_choque.state, ("assigned", "confirmed"))
        self.assertIn("No se pudo validar automáticamente", con_choque.message_ids[:1].body)
        order.auto_validate_pickings()  # reintento: toma sólo la que faltaba
        self.assertEqual(con_choque.state, "done")
        self.assertEqual(len(sana.move_ids.stock_valuation_layer_ids), 1)

    def test_choque_en_la_recepcion_no_afecta_la_entrega(self):
        self._probar_choque("recepcion")

    def test_choque_en_la_entrega_no_afecta_la_recepcion(self):
        self._probar_choque("entrega")

    def test_recepcion_sin_cfe_ni_correo_y_una_sola_vez(self):
        order = self._pedido_lineas([(self.product, -1)])
        recepcion = order.picking_ids
        correos = self.env["mail.mail"].search_count([])
        order.auto_validate_pickings()
        order.auto_validate_pickings()
        self.assertEqual(self._en_stock(self.product), 1)
        self.assertEqual(len(recepcion.move_ids.stock_valuation_layer_ids), 1)
        self.assertFalse(recepcion.cfe_emitido)
        self.assertEqual(self.env["mail.mail"].search_count([]), correos)
