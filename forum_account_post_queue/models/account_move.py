import logging
import threading
import time
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.tools import config

_logger = logging.getLogger(__name__)

# A partir de cuantas facturas seleccionadas se encola en vez de registrar en el
# momento. Con 2, seleccionar una sola sigue registrando al instante.
PARAM_MIN_FACTURAS = "forum.post_queue_min_moves"
# Presupuesto de segundos por corrida del cron. En 0 se deriva del limite que el
# servidor le pone a la pasada de crons.
PARAM_SEGUNDOS_CORRIDA = "forum.post_queue_max_seconds_per_run"
# Cuanto se supone que cuesta registrar una factura, mientras la corrida no haya
# medido ninguna de su clase. Hay dos clases porque entre una que emite CFE y
# una que no hay dos ordenes de magnitud de diferencia.
PARAM_SEGUNDOS_CFE = "forum.post_queue_secs_per_move_cfe"
PARAM_SEGUNDOS_SIN_CFE = "forum.post_queue_secs_per_move"
# Dias hacia atras que mira el barrido de CFE que quedaron sin emitir.
PARAM_DIAS_BARRIDO = "forum.post_queue_cfe_check_days"

DEFAULT_MIN_FACTURAS = 2
DEFAULT_SEGUNDOS_CFE = 300
DEFAULT_SEGUNDOS_SIN_CFE = 30
DEFAULT_DIAS_BARRIDO = 7

# Porcentaje del limite del servidor que la cola se permite usar. El resto es
# margen: el reloj del watchdog no es solo nuestro, corre para la pasada entera
# de crons de la base, asi que lo que consuman los demas nos lo descuenta.
MARGEN_DEL_LIMITE = 0.7
# Presupuesto cuando el servidor no tiene limite configurado (workers = 0, el
# modo de desarrollo). Sin limite nadie nos mata, pero igual conviene cortar y
# volver a arrancar en vez de quedarnos con el worker de crons.
PRESUPUESTO_SIN_LIMITE = 420

CRON_XMLID = "forum_account_post_queue.ir_cron_post_queued"


class AccountMove(models.Model):
    _inherit = "account.move"

    forum_post_queue_state = fields.Selection(
        selection=[("queued", "En cola"), ("error", "Error al registrar")],
        string="Cola de registro",
        copy=False,
        index=True,
        readonly=True,
        help="Marca de la cola de registro en segundo plano. Vacio = la factura "
             "no esta en la cola.",
    )
    forum_post_queue_error = fields.Text(
        string="Motivo del error",
        copy=False,
        readonly=True,
        help="Motivo por el que el cron no pudo registrar esta factura.",
    )
    forum_post_queue_uid = fields.Many2one(
        comodel_name="res.users",
        string="Encolada por",
        ondelete="set null",
        copy=False,
        readonly=True,
        index=True,
        help="Usuario que pidio el registro. El cron registra en su nombre para "
             "que las reglas de acceso y el chatter queden igual que si lo "
             "hubiera hecho el mismo.",
    )
    forum_post_queue_date = fields.Datetime(
        string="Encolada el", copy=False, readonly=True,
    )
    forum_post_queue_force = fields.Boolean(
        string="Forzar registro",
        copy=False,
        readonly=True,
        help="Equivalente al check 'Forzar' del asistente de registro: registra "
             "tambien las que tienen fecha futura, en vez de dejarlas para su fecha.",
    )
    forum_post_queue_posted_at = fields.Datetime(
        string="Registrada por la cola el",
        copy=False,
        readonly=True,
        index=True,
        help="Sello de que a este comprobante lo registro la cola. Es por donde "
             "el barrido encuentra despues los que quedaron con el CFE sin emitir.",
    )
    forum_post_queue_cfe_pendiente = fields.Boolean(
        string="CFE pendiente de la cola",
        copy=False,
        readonly=True,
        index=True,
        help="La cola registro este comprobante y el CFE quedo sin emitir. Se "
             "emite con el boton «Emitir CFE» del propio comprobante.",
    )

    # === Parametros =======================================================

    @api.model
    def _forum_queue_param(self, clave, defecto, permitir_cero=False):
        """Lee un entero de ir.config_parameter, con defecto si no sirve.

        Un valor negativo o mal escrito se ignora. El cero tambien, salvo en el
        parametro que lo usa para decir "calculalo solo".
        """
        valor = self.env["ir.config_parameter"].sudo().get_param(clave)
        try:
            valor = int(valor)
        except (TypeError, ValueError):
            return defecto
        if valor < 0 or (valor == 0 and not permitir_cero):
            return defecto
        return valor

    # === Presupuesto de tiempo ============================================

    @api.model
    def _forum_limite_servidor(self):
        """Segundos que el servidor le da a una pasada de crons antes de matarla.

        Manda `limit_time_real_cron` si es positivo; en -1, que es el default,
        el servidor cae en `limit_time_real`. En 0 no hay watchdog.

        Importa que sea el limite de la PASADA y no el de nuestro cron:
        `ir.cron._process_jobs` corre todos los jobs listos de la base bajo el
        mismo reloj, y cuando se cumple no hay excepcion que atrapar ni rollback
        que valga, es un kill del proceso maestro.
        """
        for clave in ("limit_time_real_cron", "limit_time_real"):
            try:
                limite = int(config.get(clave) or 0)
            except (TypeError, ValueError):
                limite = 0
            if limite > 0:
                return limite
        return 0

    @api.model
    def _forum_presupuesto_corrida(self):
        """Segundos que esta corrida se permite gastar."""
        presupuesto = self._forum_queue_param(
            PARAM_SEGUNDOS_CORRIDA, 0, permitir_cero=True
        )
        if presupuesto:
            return presupuesto
        limite = self._forum_limite_servidor()
        if limite:
            return max(int(limite * MARGEN_DEL_LIMITE), 1)
        return PRESUPUESTO_SIN_LIMITE

    @api.model
    def _forum_arranque_del_reloj(self, propio):
        """Desde cuando cuenta el reloj que mira el watchdog.

        En modo multihilo el hilo del cron sella `start_time` al empezar la
        pasada, asi que ahi ya esta contado lo que gastaron los crons que
        corrieron antes que este. En prefork no hay sello y se usa el arranque
        propio: esa diferencia es parte de lo que cubre el margen del limite.

        Se mira solo en un hilo de cron (`type == 'cron'`), que es la misma
        condicion con la que el servidor decide aplicar `limit_time_real_cron`.
        Un hilo http o el de una corrida de tests tambien sellan `start_time`,
        pero ese reloj no es el que nos mata.
        """
        hilo = threading.current_thread()
        if getattr(hilo, "type", None) != "cron":
            return propio
        arranque = getattr(hilo, "start_time", None)
        if arranque and 0 < arranque <= propio:
            return arranque
        return propio

    def _forum_emite_cfe(self):
        """Si a este comprobante le corresponde emitir un CFE.

        Es la diferencia entre tardar minutos y tardar un instante, asi que el
        estimado de la corrida se lleva por separado para cada clase. Deteccion
        en runtime: sin la localizacion uruguaya instalada no hay CFE que emitir
        y no hace falta depender de ella.
        """
        self.ensure_one()
        if not hasattr(self, "_uy_debe_emitir_cfe"):
            return False
        return bool(self._uy_debe_emitir_cfe())

    @api.model
    def _forum_estimado(self, emite_cfe, medido):
        """Cuanto se espera que tarde la proxima factura de esa clase.

        Se usa lo peor que midio esta misma corrida, que es el unico dato
        honesto: cuanto cuesta un comprobante depende de su tamano y de contra
        que mas este peleando el servidor en ese momento. Mientras la corrida no
        haya medido ninguna de la clase, vale el parametro.
        """
        peor = medido.get(emite_cfe)
        if peor:
            return peor
        if emite_cfe:
            return self._forum_queue_param(PARAM_SEGUNDOS_CFE, DEFAULT_SEGUNDOS_CFE)
        return self._forum_queue_param(
            PARAM_SEGUNDOS_SIN_CFE, DEFAULT_SEGUNDOS_SIN_CFE
        )

    # === Escritura de los campos de la cola ===============================

    def _forum_write_cola(self, vals):
        """Escribe los campos de la cola sin disparar el recalculo de la factura.

        Escribir cualquier cosa en una factura en borrador hace que Odoo
        reconstruya sus lineas dinamicas (impuestos, descuentos, plazos de
        pago). Sobre un lote grande eso dispara el mismo `RecursionError` del
        core que impide registrar en lote: `discount_allocation_dirty` no esta
        almacenado, su compute escribe, la escritura lo vuelve a leer, y la
        recursion crece con la cantidad de lineas del lote.

        Los campos de la cola no participan de ninguna linea dinamica, asi que
        saltear el recalculo con `skip_invoice_sync` -la misma llave que usa el
        core en `_sync_dynamic_lines`- es exacto, no un atajo.
        """
        return self.with_context(skip_invoice_sync=True).write(vals)

    # === Encolado =========================================================

    def _forum_enqueue_post(self, force_post=False):
        """Marca los borradores para que el cron los registre. Devuelve los marcados."""
        candidatos = self.filtered(lambda m: m.state == "draft")
        if not candidatos:
            return candidatos
        candidatos._forum_write_cola({
            "forum_post_queue_state": "queued",
            "forum_post_queue_error": False,
            "forum_post_queue_uid": self.env.uid,
            "forum_post_queue_date": fields.Datetime.now(),
            "forum_post_queue_force": force_post,
        })
        _logger.info(
            "[cola de registro] %s facturas encoladas por %s: %s",
            len(candidatos), self.env.user.login, candidatos.ids,
        )
        self._forum_disparar_cron()
        return candidatos

    @api.model
    def _forum_disparar_cron(self):
        """Pide que el cron corra en la proxima vuelta del planificador."""
        cron = self.env.ref(CRON_XMLID, raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def action_forum_dequeue(self):
        """Saca las facturas de la cola sin registrarlas."""
        self._forum_write_cola(
            {"forum_post_queue_state": False, "forum_post_queue_error": False}
        )
        return True

    def action_forum_requeue(self):
        """Vuelve a poner en cola las que quedaron con error."""
        for move in self.filtered(lambda m: m.state == "draft"):
            move._forum_enqueue_post(force_post=move.forum_post_queue_force)
        return True

    # === Limpieza de la marca =============================================

    def _post(self, soft=True):
        """Registrar una factura la saca de la cola, la postee el cron o el usuario."""
        registradas = super()._post(soft=soft)
        encoladas = registradas.filtered("forum_post_queue_state")
        if encoladas:
            vals = {
                "forum_post_queue_state": False,
                "forum_post_queue_error": False,
            }
            if self.env.context.get("forum_post_queue_cron"):
                # Sello de que lo registro la cola: es por donde el barrido
                # encuentra despues lo que quedo con el CFE sin emitir.
                vals["forum_post_queue_posted_at"] = fields.Datetime.now()
            encoladas._forum_write_cola(vals)
        return registradas

    def button_cancel(self):
        res = super().button_cancel()
        encoladas = self.filtered("forum_post_queue_state")
        if encoladas:
            encoladas._forum_write_cola({
                "forum_post_queue_state": False,
                "forum_post_queue_error": False,
            })
        return res

    # === Registro =========================================================

    @api.model
    def _forum_post_move(self, move):
        """Registra un comprobante con la compania y el usuario que lo encolaron.

        El contexto `validate_analytic` replica el que manda el boton del
        asistente de registro, para que el cron valide lo mismo que validaria el
        usuario registrando a mano.
        """
        move.ensure_one()
        destino = move.with_company(move.company_id).with_context(
            validate_analytic=True,
            forum_post_queue_cron=True,
        )
        usuario = move.forum_post_queue_uid
        if usuario and usuario.active and usuario.id != self.env.uid:
            destino = destino.with_user(usuario)
        destino._post(soft=not move.forum_post_queue_force)

    @api.model
    def _forum_marcar_error(self, moves, error):
        """Deja la factura fuera de la cola, marcada, con el motivo a la vista."""
        motivo = str(error) or error.__class__.__name__
        moves.sudo()._forum_write_cola({
            "forum_post_queue_state": "error",
            "forum_post_queue_error": motivo,
        })
        for move in moves:
            move.sudo().message_post(
                body=_("No se pudo registrar automaticamente: %s", motivo),
                message_type="comment",
            )

    @api.model
    def _forum_post_una(self, move):
        """Registra UNA factura y commitea. Si falla, la marca y la corrida sigue.

        De a una y no de a varias, por una razon de tiempo: la emision del CFE
        se dispara en el postcommit de este mismo commit y tarda minutos por
        comprobante, y cuando el watchdog mata la pasada de crons no hay
        rollback de lo que ya se commiteo. Una factura por commit es la unidad
        mas chica que puede quedar a medias, y la unica que entra con holgura en
        la ventana del servidor.

        El commit ademas es lo que evita que un fallo posterior voltee lo que ya
        se registro, y lo que dispara el postcommit que emite el CFE: sin
        commit, el CFE no se emitiria nunca.
        """
        try:
            with self.env.cr.savepoint():
                self._forum_post_move(move)
        except Exception as error:  # noqa: BLE001 - el cron no puede caerse
            _logger.warning(
                "[cola de registro] la factura %s quedo con error",
                move.id, exc_info=True,
            )
            self._forum_marcar_error(move, error)

        move.invalidate_recordset()
        self._forum_diferidas(move)
        ok = move.filtered(lambda m: m.state == "posted")
        self._forum_commit()
        return ok

    @api.model
    def _forum_diferidas(self, moves):
        """Saca de la cola las que Odoo dejo programadas para su fecha.

        Sin forzar, `_post` no registra las facturas con fecha futura: las deja
        en borrador con `auto_post` para que el cron del core las tome el dia que
        corresponde. Si las dejaramos marcadas, esta cola las volveria a tomar
        cada 10 minutos para siempre.
        """
        diferidas = moves.filtered(
            lambda m: m.state == "draft" and m.forum_post_queue_state == "queued"
        )
        if not diferidas:
            return
        diferidas.sudo()._forum_write_cola({"forum_post_queue_state": False})
        for move in diferidas:
            move.sudo().message_post(
                body=_(
                    "Queda programada para registrarse sola el %s, por tener fecha "
                    "futura. Se saca de la cola de registro.",
                    move.date,
                ),
                message_type="comment",
            )

    @api.model
    def _forum_commit(self):
        """Commitea, salvo en tests, donde romperia los savepoints de la prueba.

        Se mira el flag `testing` del hilo ademas del modo de test del registry:
        es el mismo par de condiciones que usa el core para decidir si puede
        commitear (ver `ir_mail_server._is_test_mode`), y el unico que cubre un
        `TransactionCase` comun.
        """
        en_test = getattr(threading.current_thread(), "testing", False)
        if en_test or self.env.registry.in_test_mode():
            return
        self.env.cr.commit()  # pylint: disable=invalid-commit

    # === CFE que quedaron sin emitir ======================================

    @api.model
    def _forum_barrer_cfe_pendientes(self):
        """Marca lo que la cola registro y quedo con el CFE sin emitir.

        Es la red para lo unico que el presupuesto no puede evitar del todo: si
        el watchdog mata la pasada mientras corre el postcommit, el comprobante
        queda registrado y commiteado con el CFE a medio armar y ya fuera de la
        cola. Antes eso solo se veia abriendo el comprobante; con la marca
        aparece en un filtro de la lista.

        La emision NO se reintenta desde aca a proposito: emitir es
        irreversible, y el reintento automatico ya existe en la localizacion
        (cron «Emitir CFE pendientes (reintento)»), apagado para no reemitir en
        lote sin control. Este barrido solo hace visible lo que dejo la cola.
        """
        if "uy_cfe_pendiente" not in self._fields:
            return self.browse()
        dias = self._forum_queue_param(PARAM_DIAS_BARRIDO, DEFAULT_DIAS_BARRIDO)
        desde = fields.Datetime.now() - timedelta(days=dias)
        posteadas = self.sudo().search([
            ("forum_post_queue_posted_at", ">=", desde),
            ("state", "=", "posted"),
        ])
        if not posteadas:
            return self.browse()

        pendientes = posteadas.filtered("uy_cfe_pendiente")
        nuevas = pendientes.filtered(lambda m: not m.forum_post_queue_cfe_pendiente)
        resueltas = (posteadas - pendientes).filtered(
            "forum_post_queue_cfe_pendiente"
        )
        if nuevas:
            nuevas._forum_write_cola({"forum_post_queue_cfe_pendiente": True})
            for move in nuevas:
                move.message_post(
                    body=_(
                        "La cola registro este comprobante pero el CFE quedo sin "
                        "emitir. Se emite con el boton «Emitir CFE»."
                    ),
                    message_type="comment",
                )
            _logger.warning(
                "[cola de registro] %s comprobantes registrados por la cola "
                "quedaron con el CFE pendiente: %s", len(nuevas), nuevas.ids,
            )
        if resueltas:
            resueltas._forum_write_cola({"forum_post_queue_cfe_pendiente": False})
        if nuevas or resueltas:
            self._forum_commit()
        return pendientes

    # === Cron =============================================================

    @api.model
    def _forum_cron_post_queued(self):
        """Registra las facturas en cola, de a una, en orden de fecha.

        El orden por fecha importa: la numeracion y la secuencia de CFE se
        asignan al registrar, asi que registrar desordenado dejaria los numeros
        desordenados respecto de las fechas.

        La corrida se corta sola antes de arrancar un comprobante que no entre
        en lo que queda del presupuesto, y se auto-dispara para seguir en la
        pasada siguiente. El primero siempre corre: si no, una cola cuyo
        comprobante mas caro no entre en el presupuesto no avanzaria nunca.
        """
        propio = time.time()
        presupuesto = self._forum_presupuesto_corrida()
        reloj = self._forum_arranque_del_reloj(propio)

        self._forum_barrer_cfe_pendientes()

        pendientes = self.search(
            [("forum_post_queue_state", "=", "queued"), ("state", "=", "draft")],
            order="date, id",
        )
        if not pendientes:
            return

        _logger.info(
            "[cola de registro] %s facturas pendientes, presupuesto de %s s",
            len(pendientes), presupuesto,
        )

        medido = {}
        registradas = 0
        for posicion, move in enumerate(pendientes):
            emite_cfe = move._forum_emite_cfe()
            estimado = self._forum_estimado(emite_cfe, medido)
            transcurrido = time.time() - reloj
            if posicion and transcurrido + estimado > presupuesto:
                _logger.info(
                    "[cola de registro] corte por presupuesto: %.0f s usados de "
                    "%s, y la que sigue se estima en %.0f s",
                    transcurrido, presupuesto, estimado,
                )
                break
            # El commit de la anterior dejo el estado en disco: se relee por si
            # alguien confirmo, cancelo o saco de la cola a esta mientras la
            # corrida iba por las de mas atras.
            if move.state != "draft" or move.forum_post_queue_state != "queued":
                continue

            comienzo = time.time()
            ok = self._forum_post_una(move)
            medido[emite_cfe] = max(
                medido.get(emite_cfe, 0.0), time.time() - comienzo
            )
            registradas += len(ok)

        quedan = self.search_count(
            [("forum_post_queue_state", "=", "queued"), ("state", "=", "draft")]
        )
        _logger.info(
            "[cola de registro] registradas %s en %.0f s, quedan %s en cola",
            registradas, time.time() - propio, quedan,
        )
        if quedan:
            self._forum_disparar_cron()
