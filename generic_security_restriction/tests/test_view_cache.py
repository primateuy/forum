from unittest.mock import patch

from lxml import etree

from odoo.modules.registry import Registry
from odoo.tests import new_test_user
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCacheDeVistasPorGrupos(TransactionCase):
    """El caché de vistas se separa por grupos en vez de vaciarse en cada get_views.

    Antes `get_views` vaciaba el caché 'templates' en cada llamada: en producción
    eran entre 80 y 160 recompilaciones por hora en los 9 workers.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.grupo_restringido = cls.env['res.groups'].create({
            'name': 'GSR prueba: campo restringido',
        })
        cls.usuario_restringido = new_test_user(
            cls.env, login='gsr_restringido',
            groups='base.group_user,base.group_partner_manager')
        cls.usuario_restringido.groups_id |= cls.grupo_restringido
        cls.usuario_libre = new_test_user(
            cls.env, login='gsr_libre',
            groups='base.group_user,base.group_partner_manager')
        cls.restriccion = cls.env['generic.security.restriction.field'].create({
            'model_id': cls.env['ir.model']._get('res.partner').id,
            'field_id': cls.env['ir.model.fields']._get('res.partner', 'ref').id,
            'group_ids': [(6, 0, cls.grupo_restringido.ids)],
            'set_invisible': True,
        })

    def _ref_invisible(self, usuario):
        """Devuelve si el campo `ref` sale invisible en el formulario de contactos."""
        res = self.env['res.partner'].with_user(usuario).get_views(
            [(False, 'form')], {'toolbar': True})
        arch = etree.fromstring(res['views']['form']['arch'])
        nodos = arch.xpath("//field[@name='ref']")
        self.assertTrue(nodos, "el formulario de contactos no tiene el campo ref")
        return all(n.get('invisible') in ('1', 'True', 'true') for n in nodos)

    def test_cada_grupo_ve_su_vista(self):
        # Alternado y repetido: si el caché se compartiera, el segundo usuario
        # recibiría la vista ya procesada para el primero.
        for _ in range(2):
            self.assertTrue(self._ref_invisible(self.usuario_restringido))
            self.assertFalse(self._ref_invisible(self.usuario_libre))

    def test_get_views_no_vacia_el_cache(self):
        vaciados = []
        original = Registry.clear_cache

        def espia(registry, *cache_names):
            vaciados.append(cache_names)
            return original(registry, *cache_names)

        with patch.object(Registry, 'clear_cache', espia):
            self._ref_invisible(self.usuario_restringido)
            self._ref_invisible(self.usuario_libre)
            self.env['res.partner'].sudo().get_views([(False, 'form')], {'toolbar': True})
        self.assertEqual(vaciados, [], "get_views no debe vaciar ningún caché")

    def test_editar_la_restriccion_se_ve_enseguida(self):
        self.assertTrue(self._ref_invisible(self.usuario_restringido))
        self.restriccion.set_invisible = False
        self.assertFalse(self._ref_invisible(self.usuario_restringido))

    def test_borrar_la_restriccion_se_ve_enseguida(self):
        self.assertTrue(self._ref_invisible(self.usuario_restringido))
        self.restriccion.unlink()
        self.assertFalse(self._ref_invisible(self.usuario_restringido))

    def test_crear_la_restriccion_se_ve_enseguida(self):
        self.restriccion.unlink()
        self.assertFalse(self._ref_invisible(self.usuario_restringido))
        self.env['generic.security.restriction.field'].create({
            'model_id': self.env['ir.model']._get('res.partner').id,
            'field_id': self.env['ir.model.fields']._get('res.partner', 'ref').id,
            'group_ids': [(6, 0, self.grupo_restringido.ids)],
            'set_invisible': True,
        })
        self.assertTrue(self._ref_invisible(self.usuario_restringido))
