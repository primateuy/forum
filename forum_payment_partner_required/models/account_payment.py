from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_date, formatLang


class AccountPayment(models.Model):
    _inherit = "account.payment"

    # Un duplicado es un pago cargado a mano: no hereda la excepción del original.
    pos_payment_method_id = fields.Many2one(copy=False)

    def _forum_exige_contacto(self):
        """Si a este pago le falta un contacto que debería tener.

        El punto de venta se reconoce por `pos_payment_method_id` y nunca por
        `pos_session_id`: `odoo_pos_oca` convirtió ese campo en un calculado sin
        guardar y en los pagos del cierre queda vacío. Usarlo impediría cerrar
        las cajas.
        """
        self.ensure_one()
        if self.partner_id or self.journal_id.forum_allow_payment_without_partner:
            return False
        if self.pos_payment_method_id or self.is_internal_transfer:
            return False
        # sudo: quien confirma puede no tener permiso sobre las hojas de gastos.
        return self.sudo().expense_sheet_id.payment_mode != "company_account"

    def _forum_check_contacto(self, en_lote=False):
        """Frena la confirmación si a algún pago le falta el proveedor o el cliente.

        Es un `UserError` a propósito: la publicación automática de Odoo sólo
        atrapa ese tipo de error para marcar el asiento y seguir con los demás.
        """
        faltan = self.filtered(lambda pago: pago._forum_exige_contacto())
        if not faltan:
            return
        if en_lote or len(faltan) > 1:
            raise UserError("\n".join([
                _("No se confirmó ningún pago. A estos les falta el proveedor o el cliente:"),
                *("- %s" % pago._forum_datos_para_mensaje() for pago in faltan),
                _("Complete el dato en cada uno y vuelva a confirmar."),
            ]))
        if faltan.partner_type == "customer":
            aviso = _("No se puede confirmar el pago porque falta el cliente.\n"
                      "Complete el campo Cliente y vuelva a confirmar.")
        else:
            aviso = _("No se puede confirmar el pago porque falta el proveedor.\n"
                      "Complete el campo Proveedor y vuelva a confirmar.")
        raise UserError("%s\n%s" % (aviso, faltan._forum_datos_para_mensaje()))

    def _forum_datos_para_mensaje(self):
        """Datos para ubicar el pago: diario, importe, fecha y memo."""
        self.ensure_one()
        return _(
            "Diario: %(diario)s. Importe: %(importe)s. Fecha: %(fecha)s. Memo: %(memo)s.",
            diario=self.journal_id.name,
            importe=formatLang(self.env, self.amount, currency_obj=self.currency_id),
            fecha=format_date(self.env, self.date),
            memo=self.ref or _("sin memo"),
        )
