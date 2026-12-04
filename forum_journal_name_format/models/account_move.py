import logging

from odoo import _, api, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = "account.move"

    @api.constrains("name", "journal_id", "date")
    def _check_forum_journal_name_format(self):
        """Impide guardar un asiento cuyo numero no respeta el formato del diario.

        Vale tanto en borrador como posteado: el dominio que usa Odoo para
        deducir el proximo numero (``_get_last_sequence_domain``) filtra por
        ``name != '/'`` pero NO por estado, asi que un asiento en borrador con
        el numero tipeado a mano ya secuestra la numeracion del diario.
        """
        for move in self:
            if move.state == "cancel":
                continue
            journal = move.journal_id
            if not journal or not journal.forum_move_name_regex:
                continue
            if journal._forum_name_is_valid(move.name, move.date):
                continue
            _logger.info(
                "Numero rechazado por formato: diario %s, asiento %s, numero %r",
                journal.code,
                move.id,
                move.name,
            )
            raise ValidationError(self._forum_name_format_error(journal, move.name))

    @api.model
    def _forum_name_format_error(self, journal, name):
        """Mensaje para el usuario que acaba de tipear el numero a mano."""
        mensaje = _(
            "El numero «%(numero)s» no respeta el formato de numeracion del "
            "diario «%(diario)s».",
            numero=name,
            diario=journal.display_name,
        )
        if journal.forum_move_name_example:
            mensaje += "\n\n" + _(
                "Un numero valido se ve asi: %(ejemplo)s",
                ejemplo=journal.forum_move_name_example,
            )
        mensaje += "\n\n" + _(
            "El campo Numero lo asigna Odoo solo. Si se escribe ahi otra cosa "
            "—un cupon, un CFE, una referencia— todos los asientos que se "
            "creen despues en este diario heredan ese texto como numeracion, "
            "incluidos los cierres de sesion del Punto de Venta.\n\n"
            "Para dejar anotado el cupon o la referencia usa el campo "
            "Referencia, o la descripcion de los apuntes."
        )
        return mensaje
