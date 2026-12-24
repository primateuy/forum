from odoo import fields, models


class StockPickingType(models.Model):
    _inherit = 'stock.picking.type'

    forum_autoconfirmar_recepcion = fields.Boolean(
        string='Confirmar sola la recepción',
        copy=False,
        help='Si la tienda no confirma la recepción, la tarea nocturna la confirma cuando '
             'se cumple el plazo desde el envío del depósito (10 días por defecto). '
             'Lo que no llegó se cancela si el envío del depósito está cerrado o si no tiene '
             'envío; si sigue abierto, queda pendiente en una recepción nueva.',
    )

    def _forum_tipo_excluido(self):
        """Tipos que nunca se confirman solos: los que emiten CFE o están integrados con WIS.

        Los campos son de otros módulos (LocalizacionUy, integracion_wis); este no depende de
        ellos, así que se leen solo si existen."""
        self.ensure_one()
        return bool(
            ('uses_cfe' in self._fields and self.uses_cfe)
            or ('integracion_wms' in self._fields and self.integracion_wms)
        )
