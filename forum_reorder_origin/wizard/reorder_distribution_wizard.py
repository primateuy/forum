# -*- coding: utf-8 -*-
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare

from odoo.addons.primate_reposicion_avanzada.models.distribution_strategy_mixin import (
    DISTRIBUTION_STRATEGIES,
)

_logger = logging.getLogger(__name__)


class ForumReorderDistributionWizard(models.TransientModel):
    _name = 'forum.reorder.distribution.wizard'
    _inherit = ['primate.distribution.strategy.mixin']
    _description = 'Distribuir stock insuficiente entre reglas del mismo origen'

    distribution_strategy = fields.Selection(
        selection=DISTRIBUTION_STRATEGIES,
        string='Estrategia de Distribución',
        required=True,
        help='Cómo repartir el stock disponible del almacén origen entre las reglas que '
             'compiten por él. Viene precargado con el último criterio aplicado, si hay '
             'uno: elegí otro y volvé a aplicar para cambiar la decisión.',
    )
    previous_strategy = fields.Selection(
        selection=DISTRIBUTION_STRATEGIES,
        string='Criterio ya aplicado',
        readonly=True,
        help='Criterio con el que se repartió la última vez. Aplicar de nuevo lo reemplaza: '
             'el reparto se recalcula desde la demanda original, no sobre el anterior.',
    )
    has_previous = fields.Boolean(
        string='Ya hay un reparto aplicado',
        readonly=True,
    )
    strategy_warehouse_ids = fields.Many2many(
        'stock.warehouse',
        'forum_reorder_distribution_wizard_wh_rel',
        'wizard_id',
        'warehouse_id',
        string='Prioridad de Almacenes',
        help='Solo para la estrategia por prioridad. El orden efectivo es el del campo '
             '"Secuencia" de cada almacén; los que no figuren se atienden al final.',
    )
    group_ids = fields.One2many(
        'forum.reorder.distribution.wizard.group',
        'wizard_id',
        string='Grupos con faltante',
        readonly=True,
    )
    orderpoint_ids = fields.Many2many(
        'stock.warehouse.orderpoint',
        'forum_reorder_distribution_wizard_op_rel',
        'wizard_id',
        'orderpoint_id',
        string='Reglas alcanzadas',
    )
    source_orderpoint_ids = fields.Many2many(
        'stock.warehouse.orderpoint',
        'forum_reorder_distribution_wizard_src_rel',
        'wizard_id',
        'orderpoint_id',
        string='Reglas a ordenar',
        help='Las reglas que el usuario mandó a ordenar. El reparto alcanza al grupo '
             'entero —todas las reglas que compiten por el mismo stock— pero sólo se '
             'ordenan éstas.',
    )
    ordenar_tras_aplicar = fields.Boolean(
        string='Ordenar al aplicar',
        help='Se llegó acá desde «Ordenar» con stock insuficiente en origen: al aplicar el '
             'criterio se ordena el resultado en el mismo paso.',
    )
    automatizar = fields.Boolean(
        string='Automatizar',
        help='Se llegó desde «Automatizar»: las reglas que se ordenen quedan con disparo '
             'automático.',
    )

    @api.model
    def default_get(self, fields_list):
        """Arma los grupos con faltante a partir de las reglas seleccionadas.

        Si no hay selección puntual, se toman todas las reglas candidatas: es el caso de
        usarlo sobre el filtro "Reglas NO cumplibles" sin tildar filas.
        """
        res = super().default_get(fields_list)
        op_obj = self.env['stock.warehouse.orderpoint']
        ids_activos = self.env.context.get('active_ids') or []
        seleccionadas = op_obj.browse(ids_activos) if ids_activos else op_obj

        grupos = op_obj._group_candidates_by_origin(restrict_to=seleccionadas or None)
        lineas_grupo, alcanzadas = [], op_obj
        for (product_id, warehouse_id), datos in grupos.items():
            if not datos['shortfall']:
                continue  # el grupo entra en el stock: nada que repartir
            del_grupo = datos['orderpoints']
            if seleccionadas and not (del_grupo & seleccionadas):
                continue  # el usuario no eligió ninguna regla de este grupo
            alcanzadas |= del_grupo
            lineas_grupo.append((0, 0, {
                'product_id': product_id,
                'origin_warehouse_id': warehouse_id,
                'demand_qty': datos['demand'],
                'available_qty': datos['available'],
                'shortfall_qty': datos['shortfall'],
                'orderpoint_count': len(del_grupo),
                'assigned_qty': sum(del_grupo.mapped('qty_to_order')),
                'applied_strategy': (del_grupo.mapped('forum_distribution_strategy') or [False])[0],
            }))

        if not lineas_grupo:
            raise UserError(_(
                'No hay grupos con faltante en la selección. Todas las reglas alcanzadas '
                'entran en el stock disponible de su almacén origen.'))

        # Precarga del criterio: el último aplicado sobre las reglas alcanzadas. Así el
        # usuario ve con qué se repartió y solo tiene que cambiar el que quiere probar, en
        # vez de que el wizard vuelva siempre a 'proporcional' y le tape la decisión previa.
        previos = [e for e in alcanzadas.mapped('forum_distribution_strategy') if e]
        anterior = previos[0] if previos else False
        ctx = self.env.context
        res.update({
            'group_ids': lineas_grupo,
            'orderpoint_ids': [(6, 0, alcanzadas.ids)],
            'source_orderpoint_ids': [(6, 0, seleccionadas.ids or alcanzadas.ids)],
            'ordenar_tras_aplicar': bool(ctx.get('forum_ordenar_tras_distribuir')),
            'automatizar': bool(ctx.get('forum_automatizar')),
            'previous_strategy': anterior,
            'has_previous': bool(anterior),
            'distribution_strategy': anterior or 'proporcional',
        })
        return res

    def action_apply(self):
        """Reparte el stock de cada grupo y escribe el resultado en qty_to_order.

        No genera ninguna orden ni ejecuta reabastecimiento: deja las cantidades listas para
        que el usuario use el botón estándar "Ordenar". Y no agrega ninguna validación sobre
        el valor escrito — una vez distribuido, qty_to_order vuelve a comportarse como el
        campo estándar de Odoo, de libre edición.

        Antes de escribir se guarda la demanda original de cada regla. Es lo que permite
        volver a entrar acá y aplicar otro criterio: el reparto se recalcula siempre desde la
        demanda original, nunca sobre el resultado del reparto anterior.
        """
        self.ensure_one()
        total_reglas = self._aplicar_reparto()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Distribución aplicada'),
                'message': _('Se recalculó "Por Ordenar" en %(reglas)s reglas de '
                             '%(grupos)s grupo(s) con el criterio "%(criterio)s". Las '
                             'cantidades quedan editables a mano, y podés volver a '
                             'distribuir con otro criterio hasta que ordenes.',
                             reglas=total_reglas, grupos=len(self.group_ids),
                             criterio=dict(DISTRIBUTION_STRATEGIES).get(
                                 self.distribution_strategy, self.distribution_strategy)),
                'type': 'success',
                'sticky': False,
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    def _aplicar_reparto(self):
        """El reparto propiamente dicho: escribe qty_to_order y devuelve cuántas reglas tocó.

        Separado de action_apply para que «Distribuir y Ordenar» use exactamente el mismo
        cálculo que «Aplicar criterio» y no haya dos repartos que puedan divergir.
        """
        self.ensure_one()
        op_obj = self.env['stock.warehouse.orderpoint']
        grupos = op_obj._group_candidates_by_origin(restrict_to=self.orderpoint_ids or None)
        prioridad_wh = self.strategy_warehouse_ids.ids
        total_reglas, detalle = 0, []

        for linea in self.group_ids:
            clave = (linea.product_id.id, linea.origin_warehouse_id.id)
            datos = grupos.get(clave)
            if not datos or not datos['shortfall']:
                continue

            del_grupo = datos['orderpoints']
            # La foto se toma antes de tocar qty_to_order, y solo la primera vez del ciclo.
            del_grupo.forum_snapshot_demand(strategy=self.distribution_strategy)
            multiple = max(del_grupo.mapped('qty_multiple') or [1]) or 1
            candidatos = [
                {
                    'key': op.id,
                    # La demanda efectiva, no qty_to_order: si ya hubo un reparto, lo que
                    # pide la regla HOY es el resultado de ese reparto y usarlo acá haría que
                    # el segundo criterio repartiera sobre las sobras del primero.
                    'demand_qty': op.forum_demand_effective,
                    'ads': self._ads_del_almacen(op),
                    'sequence': op.warehouse_id.id,
                }
                for op in del_grupo
            ]
            prioridad = [
                op.id
                for wh_id in prioridad_wh
                for op in del_grupo.filtered(lambda o: o.warehouse_id.id == wh_id)
            ]
            # El paso de reparto sale del redondeo de la unidad de medida: para "Units"
            # es 1, así que el reparto queda en unidades enteras. Sin pasarlo, el mixin
            # usa su default de 0,01 y escribe cantidades como 0,28 en productos que se
            # manejan por unidad.
            paso = del_grupo[0].product_uom.rounding or 1.0
            asignado = self.compute_partial_distribution(
                self.distribution_strategy,
                candidatos,
                datos['available'],
                multiple,
                priority_ids=prioridad,
                precision_rounding=paso,
            )
            for op in del_grupo:
                op.qty_to_order = asignado.get(op.id, 0.0)
            total_reglas += len(del_grupo)
            detalle.append('%s / %s: %s reglas, %s repartidas sobre %s pedidas' % (
                linea.product_id.display_name, linea.origin_warehouse_id.display_name,
                len(del_grupo), datos['available'], datos['demand']))

        _logger.info("Distribución de stock insuficiente aplicada (%s): %s",
                     self.distribution_strategy, '; '.join(detalle))
        return total_reglas

    def action_apply_and_order(self):
        """Reparte y ordena en un solo paso. Es a donde lleva «Ordenar» sin stock suficiente.

        Se ordena lo que quedó con cantidad: las reglas servidas enteras y las servidas a
        medias (el motor de reparto nunca baja del múltiplo de distribución del producto).
        Las que quedaron en cero no se ordenan y vuelven a su demanda original — si se las
        dejara en cero, el core las borraría al ordenar las demás y la sucursal perdería la
        regla.

        Lo mismo con las reglas del grupo que el usuario no seleccionó: entran en el reparto
        porque compiten por el mismo stock, pero no se ordenan ni quedan con el recorte
        escrito.
        """
        self.ensure_one()
        self._aplicar_reparto()
        seleccion = (self.source_orderpoint_ids or self.orderpoint_ids).exists()
        self._restaurar_demanda(self.orderpoint_ids - seleccion)

        sin_stock = seleccion.filtered(lambda o: o.qty_to_order <= 0)
        datos_sin_stock = [self._datos_de_regla(op) for op in sin_stock]
        self._restaurar_demanda(sin_stock)

        a_ordenar = seleccion - sin_stock
        if a_ordenar and self.automatizar:
            a_ordenar.write({'trigger': 'auto'})
        resultado = (a_ordenar.forum_ordenar_parcial() if a_ordenar
                     else {'pedido': {}, 'fallidas': {},
                           'pickings': self.env['stock.picking']})
        self._restaurar_fallidas(resultado)
        return self._abrir_resumen(resultado, datos_sin_stock)

    def _restaurar_fallidas(self, resultado):
        """Las reglas que el abastecimiento rechazó vuelven a pedir lo que pedían.

        No se generó ningún movimiento para ellas, así que dejarlas con el recorte del
        reparto les borraría la necesidad real —y el reparto ya cerró el ciclo, con lo que
        tampoco queda la demanda original para restaurar a mano.
        """
        Orderpoint = self.env['stock.warehouse.orderpoint']
        for op_id, motivo in resultado['fallidas'].items():
            if not motivo:
                continue
            op = Orderpoint.browse(op_id).exists()
            datos = resultado['pedido'].get(op_id) or {}
            if op and datos.get('qty_requested'):
                op.qty_to_order = datos['qty_requested']
        return True

    def _datos_de_regla(self, orderpoint):
        """Foto de una regla que no se va a ordenar, para la línea del resumen."""
        return {
            'orderpoint_id': orderpoint.id,
            'product_id': orderpoint.product_id.id,
            'warehouse_id': orderpoint.warehouse_id.id,
            'location_id': orderpoint.location_id.id,
            'origin_warehouse_id': orderpoint.origin_warehouse_id.id,
            'qty_requested': orderpoint.forum_demand_effective,
            'qty_ordered': 0.0,
        }

    def _restaurar_demanda(self, orderpoints):
        """Deshace el reparto: devuelve la cantidad a pedir a la demanda original."""
        con_foto = orderpoints.filtered(lambda o: o.forum_demand_original > 0)
        for op in con_foto:
            op.qty_to_order = op.forum_demand_original
        con_foto.forum_clear_distribution()
        return True

    def _abrir_resumen(self, resultado, datos_sin_stock):
        """Arma el wizard de resumen con una línea por regla y lo abre."""
        lineas, pendientes = [], []
        todas = [d['orderpoint_id'] for d in datos_sin_stock] + list(resultado['pedido'])
        # Al ordenar, el core borra las reglas manuales que quedan en cero: la línea del
        # resumen tiene que poder apuntar a nada sin romper la clave foránea.
        vivas = set(self.env['stock.warehouse.orderpoint'].browse(todas).exists().ids)

        def _linea(datos, estado, motivo):
            op_id = datos['orderpoint_id']
            if estado != 'completa':
                pendientes.append(op_id)
            return (0, 0, dict(datos, estado=estado, motivo=motivo,
                               orderpoint_id=op_id if op_id in vivas else False))

        for datos in datos_sin_stock:
            lineas.append(_linea(datos, 'sin_stock',
                                 _('No entró en el stock disponible del almacén origen.')))
        for op_id, datos in resultado['pedido'].items():
            motivo = resultado['fallidas'].get(op_id)
            if motivo:
                lineas.append(_linea(dict(datos, qty_ordered=0.0), 'error', motivo))
            elif float_compare(datos['qty_ordered'], datos['qty_requested'],
                               precision_digits=3) >= 0:
                lineas.append(_linea(datos, 'completa', False))
            else:
                lineas.append(_linea(
                    datos, 'incompleta',
                    _('Se ordenó lo que había disponible en el almacén origen.')))

        existentes = self.env['stock.warehouse.orderpoint'].browse(pendientes).exists()
        resumen = self.env['forum.reorder.result.wizard'].create({
            'strategy': self.distribution_strategy,
            'line_ids': lineas,
            'pendiente_ids': [(6, 0, existentes.ids)],
            'picking_ids': [(6, 0, resultado['pickings'].ids)],
        })
        return {
            'name': _('Resultado del reabastecimiento'),
            'type': 'ir.actions.act_window',
            'res_model': 'forum.reorder.result.wizard',
            'res_id': resumen.id,
            'view_mode': 'form',
            'target': 'new',
            'views': [(False, 'form')],
        }

    def _ads_del_almacen(self, orderpoint):
        """Venta diaria promedio de la regla, para la estrategia por rotación.

        Se toma del propio orderpoint: setu_advance_reordering ya mantiene ads_qty ahí. Si el
        campo no existe o está en cero, el mixin cae al orden de prioridad.
        """
        return float(getattr(orderpoint, 'ads_qty', 0.0) or 0.0)


class ForumReorderDistributionWizardGroup(models.TransientModel):
    _name = 'forum.reorder.distribution.wizard.group'
    _description = 'Grupo producto / almacén origen con faltante de stock'

    wizard_id = fields.Many2one(
        'forum.reorder.distribution.wizard', required=True, ondelete='cascade')
    product_id = fields.Many2one('product.product', string='Producto', readonly=True)
    origin_warehouse_id = fields.Many2one(
        'stock.warehouse', string='Almacén Origen', readonly=True)
    orderpoint_count = fields.Integer('Reglas', readonly=True)
    demand_qty = fields.Float('Demanda del grupo', readonly=True,
                              digits='Product Unit of Measure')
    available_qty = fields.Float('Disponible en origen', readonly=True,
                                 digits='Product Unit of Measure')
    shortfall_qty = fields.Float('Faltante', readonly=True,
                                 digits='Product Unit of Measure')
    assigned_qty = fields.Float(
        'Ya asignado', readonly=True, digits='Product Unit of Measure',
        help='Suma de lo que las reglas del grupo piden en este momento. Antes del primer '
             'reparto coincide con la demanda; después muestra el resultado del criterio '
             'que está aplicado.')
    applied_strategy = fields.Selection(
        selection=DISTRIBUTION_STRATEGIES, string='Criterio aplicado', readonly=True)
