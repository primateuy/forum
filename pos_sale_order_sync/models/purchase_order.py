from odoo import models


class PurchaseOrder(models.Model):
    _inherit = "purchase.order"

    def button_confirm(self):
        res = super().button_confirm()

        # Solo para órdenes intercompany auto-generadas
        intercompany_pos = self.filtered(lambda po: po.auto_generated)

        for po in intercompany_pos:
            po._auto_validate_intercompany_pickings()

        return res

    def _auto_validate_intercompany_pickings(self):
        """Valida la recepción intercompañía de la franquicia sin asistentes (ver sale.order)."""
        for po in self:
            po.picking_ids.filtered(lambda p: p.state == "assigned")._franquicia_validar_entrega()
