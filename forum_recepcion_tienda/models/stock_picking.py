import logging
import threading
import time
from datetime import datetime, timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare

_logger = logging.getLogger(__name__)

# Candado de la base (pg_try_advisory_lock): que nunca corran dos confirmaciones a la vez,
# sea la tarea nocturna o el script de regularización.
CANDADO_AUTOCONFIRMAR = 3874001

PARAM = 'forum_recepcion_tienda.'
DIAS_PLAZO = 10
SEGUNDOS_POR_CORRIDA = 480   # limit_time_real de producción es 600 y también corta los crons
HORA_DESDE = 22              # ventana de la tarea nocturna, hora de Uruguay
HORA_HASTA = 7
ZONA = 'America/Montevideo'


def _reloj():
    """Segundos transcurridos (aparte para poder simular el tiempo en los tests)."""
    return time.monotonic()


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    # ------------------------------------------------------------------ parámetros

    @api.model
    def _forum_param(self, clave, defecto):
        valor = self.env['ir.config_parameter'].sudo().get_param(PARAM + clave)
        try:
            return int(valor) if valor not in (None, False, '') else defecto
        except ValueError:
            _logger.warning('Parámetro %s%s inválido: %r; se usa %s', PARAM, clave, valor, defecto)
            return defecto

    # ------------------------------------------------------------------ búsqueda

    @api.model
    def _forum_recepciones_vencidas(self, dias=None, almacen_ids=None, limite=None):
        """Recepciones en Listo, de tipos marcados, con el último envío del depósito de hace
        `dias` días o más (10 por defecto). Ordenadas por fecha de envío, la más vieja primero.

        La fecha de envío es la del último movimiento HECHO del depósito que alimenta la
        recepción (una recepción puede venir de varios envíos). Las que no tienen ningún envío
        hecho no entran.

        SQL a propósito: es una agregación sobre la relación entre movimientos
        (stock_move_move_rel) de ~100.000 líneas, que el ORM no puede agrupar sin leerlas
        todas a Python. Solo lee; lo que se confirma pasa por el ORM.
        """
        dias = DIAS_PLAZO if dias is None else dias
        corte = fields.Datetime.now() - timedelta(days=dias)
        filtro_almacen = ''
        args = [corte]
        if almacen_ids:
            filtro_almacen = 'AND t.warehouse_id = ANY(%s)'
            args = [list(almacen_ids), corte]
        consulta = f"""
            SELECT p.id
              FROM stock_picking p
              JOIN stock_picking_type t ON t.id = p.picking_type_id
              JOIN stock_move m ON m.picking_id = p.id
              JOIN stock_move_move_rel r ON r.move_dest_id = m.id
              JOIN stock_move o ON o.id = r.move_orig_id AND o.state = 'done'
             WHERE p.state = 'assigned'
               AND t.forum_autoconfirmar_recepcion
               {filtro_almacen}
          GROUP BY p.id
            HAVING max(o.date) <= %s
          ORDER BY max(o.date), p.id
        """
        if limite:
            consulta += ' LIMIT %s'
            args.append(limite)
        for modelo in ('stock.picking', 'stock.picking.type', 'stock.move'):
            self.env[modelo].flush_model()
        self.env.cr.execute(consulta, args)
        return self.browse([fila[0] for fila in self.env.cr.fetchall()])

    def _forum_fecha_envio(self):
        """Fecha del último envío hecho del depósito que alimenta esta recepción."""
        self.ensure_one()
        fechas = self.move_ids.move_orig_ids.filtered(lambda o: o.state == 'done').mapped('date')
        return max(fechas) if fechas else False

    @staticmethod
    def _forum_origen_cerrado(move):
        """El envío del depósito que alimenta el movimiento ya no va a mandar nada más.

        Un movimiento sin origen cuenta como cerrado: si el depósito no tiene un envío para él,
        no va a llegar nada (decisión de Daryl, 24-12-2026). Dejarlo pendiente lo dejaba esperando
        para siempre: ninguna corrida lo vuelve a tomar, porque no hay envío del que contar el
        plazo. En el ensayo de validación eran 26 líneas, casi todas bolsas."""
        return all(o.state in ('done', 'cancel') for o in move.move_orig_ids)

    # ------------------------------------------------------------------ confirmación

    def _forum_contexto_confirmacion(self, cancelar_saldo):
        """Contexto para validar en silencio y sin asistentes.

        - ``skip_sms``: el asistente de SMS de ``stock_sms`` no lo contesta nadie.
        - ``skip_backorder``: no se pregunta por el parcial. Con ``picking_ids_not_to_backorder``
          el saldo se cancela; sin él, se crea la recepción pendiente.
        - ``skip_wms_integration``: no se notifica nada a WIS. Además saltea el control de
          múltiplos de ``stock_multiplos_validation``, que es para cuando se DISTRIBUYE: acá se
          recibe lo que el depósito ya mandó, sea múltiplo o no.
        - ``mail_notrack``: sin mensajes de seguimiento; la nota de abajo cuenta lo hecho.
        """
        ctx = {
            'skip_sms': True,
            'skip_backorder': True,
            'skip_wms_integration': True,
            'mail_notrack': True,
        }
        if cancelar_saldo:
            ctx['picking_ids_not_to_backorder'] = self.ids
        return ctx

    def _forum_autoconfirmar(self, dias=None):
        """Confirma una recepción: recibe lo que está en Tránsito y resuelve lo que falta.

        - Lo reservado (lo que ya está en «Tránsito a <tienda>») se da por recibido.
        - Lo que falta se cancela si el envío del depósito está cerrado, y queda en una
          recepción pendiente si sigue abierto.

        :return: dict con el resultado, para el informe.
        """
        self.ensure_one()
        dias = DIAS_PLAZO if dias is None else dias
        if self.state != 'assigned':
            raise UserError(_('la recepción está en «%s», no en Listo.', self.state))
        if self.picking_type_id._forum_tipo_excluido():
            raise UserError(_('el tipo de operación emite CFE o está integrado con WIS.'))

        moves = self.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        recibir = self.env['stock.move']
        cancelar = self.env['stock.move']
        pendiente = self.env['stock.move']
        u_recibidas = u_canceladas = u_pendientes = 0.0
        for move in moves:
            redondeo = move.product_uom.rounding
            cantidad = move.quantity
            if float_compare(cantidad, 0.0, precision_rounding=redondeo) > 0:
                recibir |= move
                u_recibidas += cantidad
            falta = move.product_uom_qty - cantidad
            if float_compare(falta, 0.0, precision_rounding=redondeo) > 0:
                if self._forum_origen_cerrado(move):
                    cancelar |= move
                    u_canceladas += falta
                else:
                    pendiente |= move
                    u_pendientes += falta

        resultado = {
            'recepcion': self.name,
            'almacen': self.picking_type_id.warehouse_id.name or '',
            'envio': self._forum_fecha_envio(),
            'recibidas': u_recibidas,
            'canceladas': u_canceladas,
            'pendientes': u_pendientes,
            'pendiente_en': '',
        }

        if not recibir:
            # No hay nada en Tránsito: no se valida. Se cancela lo que ya no va a llegar; si no
            # hay nada que cancelar, no se toca ni se anota (la próxima noche se vuelve a mirar).
            if not cancelar:
                resultado['estado'] = 'sin_transito'
                return resultado
            cancelar.with_context(mail_notrack=True)._action_cancel()
            resultado['estado'] = 'cancelada' if self.state == 'cancel' else 'cancelado_parcial'
            self._forum_dejar_nota(resultado, dias)
            return resultado

        for move in moves:
            move.picked = move in recibir
        cancelar_saldo = not pendiente
        res = self.with_context(**self._forum_contexto_confirmacion(cancelar_saldo)).button_validate()
        if self.state != 'done':
            nombre = res.get('res_model') if isinstance(res, dict) else res
            raise UserError(_('la validación devolvió %s en lugar de terminar.', nombre))

        # Si quedó saldo en una recepción nueva (porque hay envíos abiertos, o porque el tipo
        # crea siempre la pendiente), ahí se cancela lo que ya no va a llegar: el split del core
        # conserva el origen del movimiento.
        nuevas = self.backorder_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        sobrantes = nuevas.move_ids.filtered(
            lambda m: m.state not in ('done', 'cancel') and self._forum_origen_cerrado(m))
        sobrantes.with_context(mail_notrack=True)._action_cancel()
        resultado['pendiente_en'] = ', '.join(
            nuevas.filtered(lambda p: p.state != 'cancel').mapped('name'))

        resultado['estado'] = 'confirmada'
        self._forum_dejar_nota(resultado, dias)
        return resultado

    def _forum_dejar_nota(self, resultado, dias):
        """Nota interna en la recepción: no notifica a nadie por correo."""
        partes = [_('Confirmada automáticamente: %s días desde el envío sin confirmar en la tienda.', dias)
                  if resultado.get('estado') == 'confirmada' else
                  _('Revisada automáticamente: %s días desde el envío y no hay nada en Tránsito para recibir.', dias)]
        if resultado['recibidas']:
            partes.append(_('Recibido: %s u.', self._forum_numero(resultado['recibidas'])))
        if resultado['canceladas']:
            partes.append(_('Cancelado lo que no llegó (el envío del depósito está cerrado): %s u.',
                            self._forum_numero(resultado['canceladas'])))
        if resultado['pendientes']:
            partes.append(_('Pendiente de despacho del depósito: %(u)s u.%(en)s',
                            u=self._forum_numero(resultado['pendientes']),
                            en=_(' Queda en %s.', resultado['pendiente_en']) if resultado['pendiente_en'] else ''))
        self.with_context(mail_notrack=True).message_post(
            body=' '.join(partes), subtype_xmlid='mail.mt_note')

    @staticmethod
    def _forum_numero(valor):
        return ('%.2f' % valor).rstrip('0').rstrip('.')

    # ------------------------------------------------------------------ corrida

    @api.model
    def _forum_tomar_candado(self):
        self.env.cr.execute('SELECT pg_try_advisory_lock(%s)', [CANDADO_AUTOCONFIRMAR])
        return self.env.cr.fetchone()[0]

    @api.model
    def _forum_soltar_candado(self):
        self.env.cr.execute('SELECT pg_advisory_unlock(%s)', [CANDADO_AUTOCONFIRMAR])

    @api.model
    def _forum_confirmar_transaccion(self, confirmar):
        if confirmar and not getattr(threading.current_thread(), 'testing', False):
            self.env.cr.commit()

    @api.model
    def _forum_autoconfirmar_recepciones(self, almacen_ids=None, limite=None, segundos=None,
                                         dias=None, confirmar=True, al_terminar_cada=None):
        """Confirma las recepciones vencidas, una por una.

        Cada recepción va en su savepoint: si una falla, se deshace sola, queda anotada en su
        historial y se sigue con la próxima. Con ``confirmar`` se hace commit después de cada
        una, para no perder lo hecho si el proceso se corta; en los tests nunca hace commit.

        :param almacen_ids: solo esas tiendas (para la regularización por tienda).
        :param limite: como máximo esa cantidad de recepciones.
        :param segundos: corta al pasar ese tiempo; lo que queda lo toma la próxima corrida.
        :param al_terminar_cada: función que recibe cada resultado (el script arma el CSV).
        :return: (estado, resultados), con estado 'ocupado', 'sigue' o 'completa'.
        """
        dias = self._forum_param('dias_plazo', DIAS_PLAZO) if dias is None else dias
        if not self._forum_tomar_candado():
            _logger.info('Confirmación de recepciones: ya hay otra corriendo')
            return 'ocupado', []
        try:
            return self._forum_autoconfirmar_con_candado(
                almacen_ids, limite, segundos, dias, confirmar, al_terminar_cada)
        finally:
            self._forum_soltar_candado()

    @api.model
    def _forum_autoconfirmar_con_candado(self, almacen_ids, limite, segundos, dias, confirmar,
                                         al_terminar_cada):
        inicio = _reloj()
        recepciones = self._forum_recepciones_vencidas(dias=dias, almacen_ids=almacen_ids, limite=limite)
        resultados = []
        estado = 'completa'
        for recepcion in recepciones:
            if segundos is not None and _reloj() - inicio > segundos:
                estado = 'sigue'
                break
            t0 = _reloj()
            try:
                with self.env.cr.savepoint():
                    resultado = recepcion._forum_autoconfirmar(dias=dias)
            except Exception as error:  # noqa: BLE001 - se informa y se sigue con la próxima
                self.env.invalidate_all()
                _logger.warning('Recepción %s sin confirmar: %s', recepcion.name, error)
                resultado = {
                    'recepcion': recepcion.name, 'almacen': recepcion.picking_type_id.warehouse_id.name or '',
                    'envio': False, 'recibidas': 0.0, 'canceladas': 0.0, 'pendientes': 0.0,
                    'pendiente_en': '', 'estado': 'error', 'error': str(error)[:500],
                }
                recepcion.with_context(mail_notrack=True).message_post(
                    body=_('No se pudo confirmar automáticamente esta recepción: %s', error),
                    subtype_xmlid='mail.mt_note')
            resultado['segundos'] = round(_reloj() - t0, 2)
            resultados.append(resultado)
            self._forum_confirmar_transaccion(confirmar)
            if al_terminar_cada:
                al_terminar_cada(resultado)
        hechas = sum(1 for r in resultados if r['estado'] != 'error')
        _logger.info('Confirmación de recepciones: %s revisadas, %s con error, %s (%.0f s)',
                     hechas, len(resultados) - hechas, estado, _reloj() - inicio)
        return estado, resultados

    # ------------------------------------------------------------------ tarea nocturna

    @api.model
    def _forum_en_ventana_nocturna(self, ahora=None):
        """Dentro de la ventana de la tarea nocturna (22:00 a 07:00 de Uruguay por defecto)."""
        desde = self._forum_param('hora_desde', HORA_DESDE)
        hasta = self._forum_param('hora_hasta', HORA_HASTA)
        ahora = ahora or datetime.now(pytz.utc)
        hora = ahora.astimezone(pytz.timezone(ZONA)).hour
        if desde <= hasta:
            return desde <= hora < hasta
        return hora >= desde or hora < hasta

    @api.model
    def _cron_forum_autoconfirmar_recepciones(self):
        if not self._forum_en_ventana_nocturna():
            _logger.info('Confirmación de recepciones: fuera de la ventana nocturna, no corre')
            return 'fuera_de_horario'
        segundos = self._forum_param('segundos_por_corrida', SEGUNDOS_POR_CORRIDA)
        estado, _resultados = self._forum_autoconfirmar_recepciones(segundos=segundos)
        if estado == 'sigue':
            cron = self.env.ref('forum_recepcion_tienda.ir_cron_autoconfirmar_recepciones',
                                raise_if_not_found=False)
            if cron and cron.active:
                cron.sudo()._trigger()
        return estado
