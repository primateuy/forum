from odoo import models, fields, api

from .stock_picking import ESTADOS_PENDIENTES


class SaleOrder(models.Model):
    _inherit = "sale.order"

    numero_lineas = fields.Integer('Cantidad Líneas', compute='compute_numero_lineas', store=True)

    @api.depends('order_line')
    def compute_numero_lineas(self):
        for rec in self:
            rec.numero_lineas = len(rec.order_line)

    pos_franquicia_order_ids = fields.One2many(
        "pos.order", "sale_order_id", string="Tickets del POS de franquicia", readonly=True
    )

    def auto_validate_pickings(self):
        """Valida las operaciones del pedido creado desde el POS de una franquicia.

        Son la entrega y, si el ticket trae líneas negativas (cambio o devolución), la recepción de
        lo que el cliente devuelve (ticket 3859). El asiento va con la fecha de la venta en hora de
        Uruguay, sin depender de la zona horaria del usuario que cobra.

        Antes se llamaba a ``button_validate`` y se descartaba lo que devolvía: si devolvía un
        asistente (el de SMS, o el de entrega parcial) la entrega quedaba en «Listo» sin aviso.
        Ahora se valida sin asistentes, también sin stock reservado (queda negativo), y lo que no
        se puede validar queda anotado en la entrega.
        """
        for order in self:
            pickings = order.picking_ids.filtered(
                lambda p: p.state in ESTADOS_PENDIENTES and p._franquicia_es_automatica()
            )
            for picking in pickings:
                picking._franquicia_validar_entrega(fecha_contable=picking._franquicia_fecha_contable())
