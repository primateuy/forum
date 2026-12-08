import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class AccountJournal(models.Model):
    _inherit = "account.journal"

    forum_move_name_regex = fields.Char(
        string="Formato obligatorio del numero",
        help="Expresion regular que debe cumplir el numero (campo Numero) de los "
        "asientos de este diario. Si queda vacio no se valida nada.\n\n"
        "Sirve para que un asiento cargado a mano con el numero tipeado no se "
        "lleve puesta la numeracion de todo el diario: en Odoo 17 el numero de "
        "un asiento se deduce del ultimo asiento del mismo diario, no de una "
        "secuencia.\n\n"
        "Ejemplo para un diario de Punto de Venta:\n"
        r"^POSS/\d{4}/\d{2}/\d{5}$",
    )
    forum_move_name_date_from = fields.Date(
        string="Exigir el formato desde",
        help="Solo se valida el numero de los asientos con fecha igual o "
        "posterior a esta. Los anteriores quedan como estan, asi que el "
        "formato se puede activar sobre un diario que ya tiene numeraciones "
        "viejas sin romper nada.\n\n"
        "Vacio significa exigirlo para todos los asientos del diario, "
        "incluidos los historicos.",
    )
    forum_move_name_example = fields.Char(
        string="Ejemplo de numero valido",
        help="Se muestra en el mensaje de error para que el usuario entienda "
        "que se espera. Opcional.",
    )

    @api.constrains("forum_move_name_regex")
    def _check_forum_move_name_regex(self):
        """La expresion regular tiene que compilar, si no el constraint de los
        asientos reventaria con un error incomprensible en pleno cierre."""
        for journal in self:
            if not journal.forum_move_name_regex:
                continue
            try:
                re.compile(journal.forum_move_name_regex)
            except re.error as err:
                raise ValidationError(
                    _(
                        "La expresion regular del formato de numero del diario "
                        "«%(diario)s» no es valida: %(error)s",
                        diario=journal.display_name,
                        error=err,
                    )
                ) from err

    def _forum_name_is_valid(self, name, date=None):
        """Dice si `name` cumple el formato exigido por este diario.

        Devuelve True cuando no hay nada que validar: diario sin formato
        configurado, asiento todavia sin numerar ('/') o fecha anterior al
        corte.
        """
        self.ensure_one()
        if not self.forum_move_name_regex:
            return True
        if not name or name == "/":
            return True
        desde = self.forum_move_name_date_from
        if desde and (not date or date < desde):
            return True
        return bool(re.match(self.forum_move_name_regex, name))

    @api.onchange("forum_move_name_regex", "forum_move_name_date_from")
    def _onchange_forum_move_name_regex(self):
        """Avisa (sin bloquear) si el diario ya tiene asientos que no cumplen el
        formato desde la fecha de corte. Son los que hay que renombrar a mano
        antes de que la numeracion vuelva a encarrilarse."""
        self.ensure_one()
        if not self.forum_move_name_regex or not self._origin.id:
            return
        try:
            re.compile(self.forum_move_name_regex)
        except re.error:
            return
        dominio = [("journal_id", "=", self._origin.id), ("name", "not in", ("/", "", False))]
        if self.forum_move_name_date_from:
            dominio.append(("date", ">=", self.forum_move_name_date_from))
        infractores = [
            move
            for move in self.env["account.move"].search(dominio, order="date desc", limit=500)
            if not re.match(self.forum_move_name_regex, move.name)
        ]
        if not infractores:
            return
        return {
            "warning": {
                "title": _("Hay asientos que no cumplen este formato"),
                "message": _(
                    "%(cantidad)s asiento(s) de este diario no cumplen el formato "
                    "desde la fecha indicada. El mas reciente es «%(nombre)s» "
                    "(%(fecha)s).\n\n"
                    "Mientras el ultimo asiento del diario tenga un numero fuera "
                    "de formato, los que vengan despues lo van a seguir "
                    "heredando. Renombra a mano el primer asiento del periodo "
                    "con el formato correcto antes de dar esto por cerrado.",
                    cantidad=len(infractores),
                    nombre=infractores[0].name,
                    fecha=infractores[0].date,
                ),
            }
        }
