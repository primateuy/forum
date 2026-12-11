# -*- coding: utf-8 -*-
from odoo import _, fields, models
from odoo.exceptions import UserError


class ForumReorderWarningWizard(models.TransientModel):
    _name = 'forum.reorder.warning.wizard'
    _description = 'Alerta de Stock Insuficiente en Origen'

    message = fields.Text(
        string='Mensaje',
        readonly=True,
    )
    orderpoint_ids = fields.Many2many(
        'stock.warehouse.orderpoint',
        string='Reglas de Reabastecimiento',
    )
    has_unfulfillable = fields.Boolean(default=True)

    def action_force_replenish(self):
        """Fuerza el reabastecimiento ignorando el control de stock en origen.

        El bypass es el contexto, no un `super()`: saltear la clase del módulo dejaba afuera
        el control pero también el reabastecimiento tolerante y el proceso en segundo plano,
        y encima volvía a entrar al override —con lo que el control se evaluaba igual y el
        botón no forzaba nada (11-12-2026)—.
        """
        if self.orderpoint_ids:
            return self.orderpoint_ids.with_context(
                forum_omitir_control_origen=True).action_replenish()
        return {'type': 'ir.actions.act_window_close'}

    def action_cancel(self):
        return {'type': 'ir.actions.act_window_close'}
