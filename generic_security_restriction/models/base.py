import logging

from odoo import models, api, SUPERUSER_ID

_logger = logging.getLogger(__name__)


class Base(models.AbstractModel):
    _inherit = 'base'

    @api.model
    def get_views(self, views, options=None):

        res = super(Base, self).get_views(
            views=views, options=options)

        if self._uid == SUPERUSER_ID:
            return res

        for view in res['views']:

            if res['views'].get(view, {}).get('toolbar', {}).get('print', []):

                hidden_reports = self.env.user.hidden_reports_ids
                hidden_reports += self.env.user.groups_id.mapped(
                    'hidden_report_ids')

                new_print_actions = []
                for act in res['views'][view]['toolbar']['print']:

                    if act['id'] not in hidden_reports.ids:
                        # Remove field that contains user or groups
                        # restrictions to avoid passing it to js client.
                        act.pop('hide_for_user_ids', False)
                        act.pop('hide_for_group_ids', False)
                        new_print_actions += [act]
                res['views'][view]['toolbar']['print'] = new_print_actions

            # Remove restricted actions from view
            if res['views'].get(view, {}).get('toolbar', {}).get('action', []):

                hidden_actions = self.env.user.hidden_actions_ids
                hidden_actions += self.env.user.groups_id.mapped(
                    'hidden_actions_ids')
                # check hided server actions
                hidden_server_actions = self.env.user.hidden_server_actions_ids
                hidden_server_actions += self.env.user.groups_id.mapped(
                    'hidden_server_actions_ids')
                new_window_actions = []
                for act in res['views'][view]['toolbar']['action']:

                    if act['id'] not in (
                            hidden_actions.ids + hidden_server_actions.ids):
                        act.pop('restrict_group_ids', False)
                        act.pop('hide_from_user_ids', False)
                        new_window_actions += [act]
                res['views'][view]['toolbar']['action'] = new_window_actions

            if res['views'].get(view, {}).get('toolbar', {}).get('relate', []):

                hidden_actions = self.env.user.hidden_actions_ids
                hidden_actions += self.env.user.groups_id.mapped(
                    'hidden_actions_ids')
                # check hided server actions related
                hidden_server_actions = self.env.user.hidden_server_actions_ids
                hidden_server_actions += self.env.user.groups_id.mapped(
                    'hidden_server_actions_ids')
                new_related_actions = []
                for act in res['views'][view]['toolbar']['relate']:

                    if act['id'] not in (
                            hidden_actions.ids + hidden_server_actions.ids):
                        act.pop('restrict_group_ids', False)
                        act.pop('hide_from_user_ids', False)
                        new_related_actions += [act]
                res['views'][view]['toolbar']['relate'] = new_related_actions

        return res

    @api.model
    def _get_view_cache_key(self, view_id=None, view_type='form', **options):
        """Separa el caché de vistas por los grupos del usuario.

        Las restricciones de campos y de botones de estadística se aplican al
        post-procesar la vista y dependen de los grupos del usuario
        (`_postprocess_tag_field`, `_postprocess_tag_button` en ir.ui.view). Con
        la clave estándar, la vista ya procesada para un usuario se le servía a
        otro con grupos distintos.

        🔴 Antes eso se resolvía vaciando el caché 'templates' en cada
        `get_views`: cada vez que alguien abría una pantalla del backend, los 9
        workers tenían que recompilar todas las vistas y plantillas QWeb (medido
        en producción el 19-12-2026: entre 80 y 160 vaciados por hora). Con los
        grupos en la clave, cada combinación de grupos tiene su propia vista
        cacheada y no hace falta vaciar nada al leerla.
        """
        key = super()._get_view_cache_key(view_id, view_type, **options)
        return key + (tuple(sorted(self.env.user.groups_id.ids)),)
