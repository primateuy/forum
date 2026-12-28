import logging
import time

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_is_zero

_logger = logging.getLogger(__name__)

# Estados de una entrega de franquicia que todavía se puede validar sola.
# «waiting» queda afuera a propósito: espera otra operación encadenada.
ESTADOS_PENDIENTES = ("assigned", "confirmed")

# Zona horaria de la fecha contable. ``date_order`` se guarda en UTC: tomar su fecha tal cual pone
# las ventas hechas después de las 21:00 de Uruguay en el día siguiente (ticket 3859).
TZ_FECHA_CONTABLE = "America/Montevideo"


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _franquicia_contexto_validacion(self, fecha_contable=None):
        """Contexto para validar sin asistentes.

        - ``skip_sms``: el asistente de SMS de ``stock_sms`` aparece la primera vez que se valida
          una entrega a un contacto con teléfono, y en el flujo automático nadie lo contesta: el
          ``button_validate`` devolvía la acción del asistente y la entrega quedaba en «Listo».
        - ``skip_backorder`` + ``picking_ids_not_to_backorder``: si se entrega menos de lo pedido no
          se pregunta por la entrega parcial y el saldo se cancela.
        - ``force_period_date``: fecha del asiento de valuación.
        """
        ctx = {
            "skip_sms": True,
            "skip_backorder": True,
            "picking_ids_not_to_backorder": self.ids,
        }
        if fecha_contable:
            ctx["force_period_date"] = fecha_contable
        return ctx

    def _franquicia_validar_entrega(self, cantidades=None, fecha_contable=None):
        """Valida entregas automáticas de franquicia sin pasar por ningún asistente.

        Carga en cada movimiento la cantidad pedida (o la de ``cantidades``, por id de movimiento)
        aunque no haya stock reservado: el stock puede quedar negativo, que es lo acordado con
        Forum (22-12-2026). Una entrega que no se puede validar no corta a las demás: se deshace
        sola, queda anotada en su historial y se devuelve.

        :param cantidades: dict ``{stock.move id: cantidad}`` para corregir lo que se entrega.
            Si todas las cantidades de una entrega quedan en 0, la entrega se cancela.
        :param fecha_contable: fecha del asiento de valuación; por defecto, hoy.
        :return: las entregas que no quedaron hechas.
        """
        cantidades = cantidades or {}
        fallidas = self.browse()
        for picking in self:
            if picking.state in ("done", "cancel"):
                continue
            try:
                with self.env.cr.savepoint():
                    picking._franquicia_validar_una(cantidades, fecha_contable)
            except Exception as error:  # noqa: BLE001 - se informa y se sigue con la próxima
                fallidas |= picking
                _logger.warning("Entrega de franquicia %s sin validar: %s", picking.name, error)
                picking.message_post(
                    body=_("No se pudo validar automáticamente esta entrega: %s", error)
                )
        return fallidas

    def _franquicia_validar_una(self, cantidades, fecha_contable):
        self.ensure_one()
        self._franquicia_alinear_punto_emision()
        moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        for move in moves:
            cantidad = cantidades.get(move.id, move.product_uom_qty)
            move.quantity = cantidad
            move.picked = not float_is_zero(cantidad, precision_rounding=move.product_uom.rounding)
        if not any(moves.mapped("picked")):
            # Corregida a cero entera: no se entrega nada.
            self.action_cancel()
            self.message_post(body=_("Entrega cancelada: la cantidad corregida es cero."))
            return
        res = self.with_context(**self._franquicia_contexto_validacion(fecha_contable)).button_validate()
        if self.state != "done":
            nombre = res.get("res_model") if isinstance(res, dict) else res
            raise UserError(_("la validación devolvió %s en lugar de terminar.", nombre))

    def _franquicia_alinear_punto_emision(self):
        """Corrige el punto de emisión que quedó de otra compañía.

        Las entregas creadas entre el 1 y el 5 de octubre de 2026 tomaron el punto de emisión de la
        franquicia, cuando el tipo de operación todavía lo tenía así. Al validar, el control de
        compañías lo rechaza. Se usa el que tiene hoy el tipo de operación, que es de FORUM. No
        tiene efecto fiscal: validar no emite e-Remito.
        """
        self.ensure_one()
        actual = self.punto_emision_id
        if not actual or actual.company_id in (self.company_id, self.env["res.company"]):
            return
        nuevo = self.picking_type_id.punto_emision_id
        if nuevo.company_id and nuevo.company_id != self.company_id:
            return  # el tipo tampoco sirve: que lo frene la validación y quede anotado
        self.punto_emision_id = nuevo
        self.message_post(body=_(
            "Punto de emisión corregido de «%(viejo)s» (%(compania)s) a «%(nuevo)s» para poder validar.",
            viejo=actual.display_name, compania=actual.company_id.name, nuevo=nuevo.display_name or "-",
        ))

    def _franquicia_es_automatica(self):
        """Entrega al cliente, o recepción de lo que el cliente devuelve o cambia.

        Una recepción que no viene del cliente (del depósito, de un proveedor) la confirma la
        tienda: no se valida sola. Mismo criterio que ``_franquicia_dominio_pendientes``.
        """
        self.ensure_one()
        return self.picking_type_code == "outgoing" or (
            self.picking_type_code == "incoming" and self.location_id.usage == "customer"
        )

    @api.model
    def _franquicia_dominio_pendientes(self):
        """Entregas y recepciones del cliente, sin terminar, de ventas del POS de una franquicia.

        Mismo criterio que ``_franquicia_es_automatica``.
        """
        return [
            ("sale_id.pos_franquicia_order_ids", "!=", False),
            ("state", "in", list(ESTADOS_PENDIENTES)),
            "|", ("picking_type_code", "=", "outgoing"),
            "&", ("picking_type_code", "=", "incoming"), ("location_id.usage", "=", "customer"),
        ]

    def _franquicia_fecha_contable(self):
        """Fecha del pedido de venta en hora de Uruguay, para el asiento de valuación."""
        self.ensure_one()
        momento = self.sale_id.date_order
        if not momento:
            return False
        return fields.Date.context_today(self.with_context(tz=TZ_FECHA_CONTABLE), timestamp=momento)

    @api.model
    def _cron_validar_entregas_franquicia(self, limite=500, segundos=480, commit=True):
        """Reintenta las entregas y recepciones de cliente de franquicia que quedaron sin validar.

        Cada entrega se valida con la fecha de su pedido de venta, en hora de Uruguay. Con ``commit`` se confirma una
        por una para no perder lo hecho si el proceso se corta; en los tests va en False.
        ``segundos`` queda por debajo de los 600 s a los que producción corta los procesos.
        """
        inicio = time.monotonic()
        pickings = self.search(self._franquicia_dominio_pendientes(), order="id", limit=limite)
        hechas = fallidas = 0
        for picking in pickings:
            if time.monotonic() - inicio > segundos:
                break
            fecha = picking._franquicia_fecha_contable()
            if picking._franquicia_validar_entrega(fecha_contable=fecha):
                fallidas += 1
            else:
                hechas += 1
            if commit:
                self.env.cr.commit()
        _logger.info(
            "Entregas de franquicia: %s validadas, %s con error, %s revisadas",
            hechas, fallidas, hechas + fallidas,
        )
        return hechas, fallidas
