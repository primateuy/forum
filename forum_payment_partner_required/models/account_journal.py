from odoo import _, api, fields, models
from odoo.exceptions import AccessError


class AccountJournal(models.Model):
    _inherit = "account.journal"

    forum_allow_payment_without_partner = fields.Boolean(
        string="Permitir pagos sin proveedor o cliente",
        copy=False,
        tracking=True,
        help="Apagado, en este diario no se puede confirmar un pago sin proveedor "
             "o cliente. Prenderlo sólo si el diario se usa para pagos donde ese "
             "dato no se conoce.",
    )

    def _forum_check_puede_cambiar_interruptor(self):
        """Sólo un administrador de contabilidad cambia el interruptor.

        No alcanza con el permiso del modelo: Odoo también le da escritura sobre
        los diarios al administrador de inventario.
        """
        if self.env.su or self.env.user.has_group("account.group_account_manager"):
            return
        raise AccessError(_(
            "Sólo un administrador de contabilidad puede cambiar "
            "«Permitir pagos sin proveedor o cliente»."
        ))

    @api.model_create_multi
    def create(self, vals_list):
        journals = super().create(vals_list)
        # Se mira el diario creado y no `vals_list`: el valor también puede llegar
        # por un `default_` del contexto.
        if any(journals.mapped("forum_allow_payment_without_partner")):
            self._forum_check_puede_cambiar_interruptor()
        return journals

    def write(self, vals):
        if "forum_allow_payment_without_partner" in vals:
            self._forum_check_puede_cambiar_interruptor()
        return super().write(vals)
