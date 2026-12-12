# -*- coding: utf-8 -*-
from odoo import _, api, fields, models

from odoo.addons.primate_reposicion_avanzada.models.distribution_strategy_mixin import (
    DISTRIBUTION_STRATEGIES,
)

ESTADOS = [
    ('completa', 'Ordenada completa'),
    ('incompleta', 'Ordenada incompleta'),
    ('sin_stock', 'Sin stock disponible'),
    ('error', 'Con error'),
]


class ForumReorderResultWizard(models.TransientModel):
    """Qué se ordenó y qué no, después de repartir el stock insuficiente del origen.

    Las líneas se arman con la foto tomada ANTES de ordenar: el core recalcula la cantidad a
    pedir y borra las reglas manuales que quedan en cero, así que después de ordenar ya no
    se puede reconstruir qué pedía cada una.
    """

    _name = 'forum.reorder.result.wizard'
    _description = 'Resumen del reabastecimiento con stock insuficiente'

    strategy = fields.Selection(
        selection=DISTRIBUTION_STRATEGIES,
        string='Criterio Aplicado',
        readonly=True,
    )
    line_ids = fields.One2many(
        'forum.reorder.result.wizard.line', 'wizard_id', string='Detalle', readonly=True)
    pendiente_ids = fields.Many2many(
        'stock.warehouse.orderpoint',
        'forum_reorder_result_wizard_op_rel', 'wizard_id', 'orderpoint_id',
        string='Reglas sin cumplir',
        help='Las que quedaron sin ordenar, incompletas o con error y siguen existiendo.')
    picking_ids = fields.Many2many(
        'stock.picking',
        'forum_reorder_result_wizard_picking_rel', 'wizard_id', 'picking_id',
        string='Operaciones Generadas')
    completas = fields.Integer(compute='_compute_contadores')
    incompletas = fields.Integer(compute='_compute_contadores')
    sin_stock = fields.Integer(compute='_compute_contadores')
    con_error = fields.Integer(compute='_compute_contadores')
    total = fields.Integer(compute='_compute_contadores')
    qty_requested = fields.Float(compute='_compute_contadores',
                                 digits='Product Unit of Measure')
    qty_ordered = fields.Float(compute='_compute_contadores',
                               digits='Product Unit of Measure')

    @api.depends('line_ids.estado', 'line_ids.qty_requested', 'line_ids.qty_ordered')
    def _compute_contadores(self):
        for wizard in self:
            lineas = wizard.line_ids
            wizard.completas = len(lineas.filtered(lambda l: l.estado == 'completa'))
            wizard.incompletas = len(lineas.filtered(lambda l: l.estado == 'incompleta'))
            wizard.sin_stock = len(lineas.filtered(lambda l: l.estado == 'sin_stock'))
            wizard.con_error = len(lineas.filtered(lambda l: l.estado == 'error'))
            wizard.total = len(lineas)
            wizard.qty_requested = sum(lineas.mapped('qty_requested'))
            wizard.qty_ordered = sum(lineas.mapped('qty_ordered'))

    def action_ver_pendientes(self):
        """Abre la lista de reglas que quedaron sin cumplir o a medias."""
        self.ensure_one()
        return {
            'name': _('Reglas sin cumplir'),
            'type': 'ir.actions.act_window',
            'res_model': 'stock.warehouse.orderpoint',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', self.pendiente_ids.ids)],
            'context': {'create': False},
        }

    def action_ver_operaciones(self):
        """Abre las operaciones de stock que generó este reabastecimiento."""
        self.ensure_one()
        return {
            'name': _('Operaciones generadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'stock.picking',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', self.picking_ids.ids)],
        }


class ForumReorderResultWizardLine(models.TransientModel):
    _name = 'forum.reorder.result.wizard.line'
    _description = 'Línea del resumen de reabastecimiento'
    _order = 'estado, id'

    wizard_id = fields.Many2one(
        'forum.reorder.result.wizard', required=True, ondelete='cascade')
    orderpoint_id = fields.Many2one(
        'stock.warehouse.orderpoint', string='Regla', ondelete='set null',
        help='Vacío si el reabastecimiento la dejó satisfecha: el core borra las reglas '
             'manuales que quedan en cero.')
    product_id = fields.Many2one(
        'product.product', string='Producto', ondelete='cascade', readonly=True)
    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Sucursal', ondelete='cascade', readonly=True)
    location_id = fields.Many2one(
        'stock.location', string='Ubicación', ondelete='cascade', readonly=True)
    origin_warehouse_id = fields.Many2one(
        'stock.warehouse', string='Almacén Origen', ondelete='cascade', readonly=True)
    qty_requested = fields.Float(
        string='Pedía', readonly=True, digits='Product Unit of Measure')
    qty_ordered = fields.Float(
        string='Se ordenó', readonly=True, digits='Product Unit of Measure')
    qty_missing = fields.Float(
        string='Quedó sin pedir', compute='_compute_qty_missing',
        digits='Product Unit of Measure')
    estado = fields.Selection(selection=ESTADOS, string='Estado', readonly=True)
    motivo = fields.Char(string='Motivo', readonly=True)

    @api.depends('qty_requested', 'qty_ordered')
    def _compute_qty_missing(self):
        for linea in self:
            linea.qty_missing = max(linea.qty_requested - linea.qty_ordered, 0.0)
