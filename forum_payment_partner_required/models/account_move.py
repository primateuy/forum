from odoo import models


class AccountMove(models.Model):
    _inherit = "account.move"

    def _post(self, soft=True):
        """No confirma pagos sin contacto.

        Va acá y no en `account.payment.action_post` porque «Validar asientos», la
        publicación automática y la cola de registro llegan directo a `_post`. Y va
        antes de `super()` para que un rechazo no gaste número.
        """
        borradores = self.filtered(lambda asiento: asiento.state == "draft")
        pagos = borradores.payment_id | borradores.payment_ids
        pagos._forum_check_contacto(en_lote=len(self) > 1)
        return super()._post(soft=soft)
