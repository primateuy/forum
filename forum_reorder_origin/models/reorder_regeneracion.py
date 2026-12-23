# -*- coding: utf-8 -*-
"""Avance de la regeneración del informe de reabastecimiento (Fase 1, ticket 3836).

La regeneración corre en segundo plano, almacén por almacén, y se corta antes del
`limit_time_real` de los workers: cada ejecución del cron hace lo que entra en su tope y se
vuelve a disparar hasta terminar. Entre una ejecución y la siguiente, el avance vive acá.

No se guarda en `ir.config_parameter` a propósito: escribir un parámetro vacía las cachés de
TODOS los workers, y la regeneración escribe el avance una vez por almacén (unas 48 veces),
también de día cuando alguien aprieta «Actualizar informe».
"""
from odoo import api, fields, models


class ForumReorderRegeneracion(models.Model):
    _name = 'forum.reorder.regeneracion'
    _description = 'Avance de la regeneración del informe de reabastecimiento'

    pendientes = fields.Text(
        string="Ubicaciones pendientes",
        help="Ids de las ubicaciones de reposición que faltan en la vuelta en curso, separados "
             "por coma. Vacío: no hay una vuelta en curso.")
    en_curso_desde = fields.Datetime(string="Vuelta en curso desde", copy=False)
    ultima_completa = fields.Datetime(string="Última regeneración completa", copy=False)
    ultimo_error = fields.Text(string="Último error", copy=False)

    @api.model
    def _registro(self):
        """El único registro de avance; lo crea si no existe."""
        registro = self.sudo().search([], limit=1)
        return registro or self.sudo().create({})

    def _pendientes(self):
        self.ensure_one()
        return [int(x) for x in (self.pendientes or '').split(',') if x.strip()]

    def _guardar_pendientes(self, ids):
        self.ensure_one()
        self.pendientes = ','.join(str(i) for i in ids)
