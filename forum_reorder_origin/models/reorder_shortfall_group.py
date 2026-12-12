# -*- coding: utf-8 -*-
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class ForumReorderShortfallGroup(models.Model):
    """Un renglón por conflicto de stock: (variante, almacén origen).

    Existe porque la lista de reglas muestra el conflicto repartido en tantas filas como
    sucursales lo pidan, y el conflicto es UNO: las 36 reglas de un perfume que salen del
    centro logístico compiten por el mismo stock. Leer 36 filas para entender que faltan 841
    unidades obliga a sumar a mano; acá eso es un renglón.

    Es una FOTO, igual que la columna de faltante de la regla, y por la misma razón: el
    disponible en origen es free_qty con contexto de almacén, que no es una columna de la
    base y que ninguna dependencia de Odoo puede seguir. Con ~31 mil grupos y ~790 mil reglas
    candidatas, calcularlo al vuelo en cada apertura de la pantalla no es viable. Se refresca
    con «Recalcular Faltante en Origen» o con el botón Actualizar de la propia vista.
    """
    _name = 'forum.reorder.shortfall.group'
    _description = 'Faltante en origen por producto y almacén'
    _order = 'shortfall_qty desc, id'
    _rec_name = 'product_id'

    product_id = fields.Many2one(
        'product.product',
        string='Producto',
        required=True,
        ondelete='cascade',
        index=True,
    )
    origin_warehouse_id = fields.Many2one(
        'stock.warehouse',
        string='Almacén Origen',
        required=True,
        ondelete='cascade',
        index=True,
    )
    company_id = fields.Many2one(
        'res.company',
        string='Compañía',
        related='origin_warehouse_id.company_id',
        store=True,
        index=True,
    )
    orderpoint_count = fields.Integer(
        string='Reglas',
        help='Cuántas reglas de reabastecimiento compiten por este stock.',
    )
    demand_qty = fields.Float(
        string='Piden entre todas',
        digits='Product Unit of Measure',
    )
    available_qty = fields.Float(
        string='Disponible en origen',
        digits='Product Unit of Measure',
        group_operator=False,
        help='Lo que hay en el almacén origen para este producto. No se totaliza: sumar el '
             'disponible de grupos distintos no significa nada, porque cada uno mira el '
             'stock de su propio almacén y el mismo stock aparecería contado varias veces.',
    )
    shortfall_qty = fields.Float(
        string='Faltante',
        digits='Product Unit of Measure',
        help='Lo que piden las reglas menos lo que hay en el origen. Es el faltante del '
             'grupo entero, no el de una regla.',
    )
    coverage_rate = fields.Float(
        string='Cobertura',
        group_operator=False,
        help='Qué parte de lo pedido alcanza a cubrir el stock del origen. Promediar esta '
             'columna entre grupos no significa nada, así que no se totaliza.',
    )
    estado = fields.Selection(
        [('sin_stock', 'Sin stock en origen'),
         ('parcial', 'Alcanza sólo para algunas'),
         ('cubierto', 'Cumplible')],
        string='Estado',
        required=True,
        index=True,
        help='Sin stock: el origen está en cero, no hay nada para repartir y ningún criterio '
             'de distribución cambia eso; hay que reponer el almacén origen.\n'
             'Alcanza sólo para algunas: hay stock, pero no para todas las reglas. Es el '
             'caso que resuelve el criterio de distribución.\n'
             'Cumplible: el stock del origen alcanza para todas.',
    )
    compute_date = fields.Datetime(
        string='Calculado el',
        help='Cuándo se tomó esta foto del stock en origen.',
    )

    _sql_constraints = [
        ('producto_origen_unico',
         'unique(product_id, origin_warehouse_id)',
         'Ya existe un renglón para este producto y almacén origen.'),
    ]

    # ------------------------------------------------------------------
    # Refresco
    # ------------------------------------------------------------------

    @api.model
    def _forum_refrescar(self):
        """Rehace la foto completa a partir del agrupador de reglas.

        Se borra y se vuelve a crear en vez de actualizar renglón por renglón: el agrupador
        ya devuelve el estado final de los ~31 mil grupos en una sola pasada, y comparar cada
        uno contra lo guardado costaría más que rehacerlos. La tabla no la referencia nadie,
        así que no hay ids que preservar.
        """
        orderpoint_obj = self.env['stock.warehouse.orderpoint']
        grupos = orderpoint_obj._origin_group_demands()
        ahora = fields.Datetime.now()

        valores = []
        for (product_id, warehouse_id), datos in grupos.items():
            demanda = datos['demand'] or 0.0
            disponible = datos['available'] or 0.0
            faltante = datos['shortfall'] or 0.0
            if faltante <= 0:
                estado = 'cubierto'
            elif disponible <= 0:
                estado = 'sin_stock'
            else:
                estado = 'parcial'
            valores.append({
                'product_id': product_id,
                'origin_warehouse_id': warehouse_id,
                'orderpoint_count': len(datos.get('_ids') or []),
                'demand_qty': demanda,
                'available_qty': disponible,
                'shortfall_qty': faltante,
                # Se trunca en 100: un origen con más stock del que piden sigue siendo
                # cobertura completa, y un 340 % en la columna sólo distrae.
                'coverage_rate': min(disponible / demanda * 100.0, 100.0) if demanda else 0.0,
                'estado': estado,
                'compute_date': ahora,
            })

        self.sudo().search([]).unlink()
        if valores:
            self.sudo().create(valores)
        _logger.info('Faltante en origen: %s grupos recalculados.', len(valores))
        return len(valores)

    @api.model
    def action_refrescar(self):
        """Botón Actualizar de la vista: rehace la foto y recarga la lista."""
        cantidad = self._forum_refrescar()
        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
            'params': {'cantidad': cantidad},
        }

    # ------------------------------------------------------------------
    # Navegación
    # ------------------------------------------------------------------

    def _forum_dominio_de_reglas(self):
        """Las reglas que componen estos grupos.

        Se filtra además por demanda positiva para no arrastrar reglas que ya se ordenaron o
        que quedaron en cero: son las mismas candidatas que entraron al cálculo.
        """
        orderpoint_obj = self.env['stock.warehouse.orderpoint']
        campo = orderpoint_obj.DEMAND_FIELD
        if len(self) == 1:
            return [('product_id', '=', self.product_id.id),
                    ('origin_warehouse_id', '=', self.origin_warehouse_id.id),
                    (campo, '>', 0)]
        # Varios grupos: el producto de uno puede convivir con el origen de otro, así que no
        # alcanza con cruzar las dos listas. Se resuelven los ids grupo por grupo.
        ids = set()
        for grupo in self:
            ids.update(orderpoint_obj.search(grupo._forum_dominio_de_reglas()).ids)
        return [('id', 'in', list(ids))]

    def action_ver_reglas(self):
        """Abre las reglas de reabastecimiento de este grupo, las N juntas."""
        dominio = self._forum_dominio_de_reglas()
        if len(self) == 1:
            nombre = _('Reglas de %(producto)s desde %(origen)s') % {
                'producto': self.product_id.display_name,
                'origen': self.origin_warehouse_id.display_name,
            }
        else:
            nombre = _('Reglas de %s grupos') % len(self)
        return {
            'type': 'ir.actions.act_window',
            'name': nombre,
            'res_model': 'stock.warehouse.orderpoint',
            'view_mode': 'tree,form',
            'domain': dominio,
            'context': {'create': False},
        }

    def action_distribuir(self):
        """Abre el wizard de criterio de distribución sobre las reglas de este grupo.

        Sólo tiene sentido donde hay algo para repartir: con el origen en cero el wizard no
        podría asignar nada, y con el grupo cubierto no hay conflicto.
        """
        repartibles = self.filtered(lambda g: g.estado == 'parcial')
        if not repartibles:
            raise UserError(_(
                'No hay nada para repartir en la selección.\n\n'
                'Los grupos sin stock en origen tienen el almacén de origen en cero: ningún '
                'criterio de distribución puede asignar unidades que no existen, hay que '
                'reponer el origen. Los grupos cumplibles ya entran en el stock disponible.'))
        reglas = self.env['stock.warehouse.orderpoint'].search(
            repartibles._forum_dominio_de_reglas())
        if not reglas:
            raise UserError(_(
                'Las reglas de este grupo ya no tienen demanda pendiente. Actualizá la '
                'pantalla para rehacer la foto del stock en origen.'))
        accion = self.env['ir.actions.act_window']._for_xml_id(
            'forum_reorder_origin.action_forum_reorder_distribution')
        accion['context'] = {'active_ids': reglas.ids, 'active_model': reglas._name}
        return accion
