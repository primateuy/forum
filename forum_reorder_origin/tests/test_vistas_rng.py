# -*- coding: utf-8 -*-
"""Las vistas del módulo tienen que cargar también en el core 17 de PRODUCCIÓN (Forum, 21-12-2026).

El 21-12 el `-u` de producción 2.8.0 → 2.9.0 murió con «Invalid view
forum.reorder.shortfall.group.tree». El core de producción es más viejo que el de desarrollo y
su RelaxNG no admite `help` en un `<field>` de lista: `schema_valid` loguea «Invalid attribute
help for element field» y la vista entera se rechaza. En desarrollo y en support pasaba, así
que ningún test lo veía.

Lo que protege de verdad es el primer test: ninguna vista que Odoo valida con RelaxNG (lista,
búsqueda, calendario, gráfico, pivot, actividad) usa `help` en un `<field>`. Esa ayuda va en el
campo del modelo, que es lo que muestra el encabezado de la columna. El segundo valida las
vistas con el core en el que corre; con el core de desarrollo NO hubiera visto este error,
porque ese RNG sí admite el atributo.
"""
from lxml import etree

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestVistasRng(TransactionCase):

    def _vistas_del_modulo(self):
        ids = self.env['ir.model.data'].search([
            ('module', '=', 'forum_reorder_origin'),
            ('model', '=', 'ir.ui.view'),
        ]).mapped('res_id')
        return self.env['ir.ui.view'].browse(ids).exists()

    # Tipos que Odoo 17 valida con RelaxNG (tools/view_validation.py, schema_valid).
    TIPOS_RNG = ('tree', 'search', 'calendar', 'graph', 'pivot', 'activity')

    def test_ninguna_lista_con_help_en_field(self):
        """Un `help` en un `<field>` de una vista validada por RelaxNG rompe el `-u` en el core
        de producción (en `<filter>` sí se admite)."""
        culpables = []
        for vista in self._vistas_del_modulo():
            arch = etree.fromstring(vista.arch_db)
            if vista.type in self.TIPOS_RNG:
                # Primaria o heredada: todo lo que agrega cae en una vista validada por RNG.
                campos = arch.xpath('//field[@help]')
            else:
                # Listas embebidas en un formulario: no pasan por RNG, pero mejor no tenerlas.
                campos = arch.xpath('//tree//field[@help] | //list//field[@help]')
            culpables += ['%s: %s' % (vista.xml_id, c.get('name')) for c in campos]
        self.assertFalse(culpables, 'help en <field> de lista (inválido en el core de '
                                    'producción): %s' % ', '.join(culpables))

    def test_vistas_validan(self):
        """Todas las vistas del módulo pasan la validación completa del core."""
        vistas = self._vistas_del_modulo()
        self.assertIn(self.env.ref('forum_reorder_origin.view_forum_reorder_shortfall_group_tree'),
                      vistas)
        vistas._check_xml()

    def test_la_ayuda_de_disponible_sigue_en_la_columna(self):
        """Sacar el `help` de la vista no le quita la ayuda al usuario: la lleva el campo."""
        campo = self.env['forum.reorder.shortfall.group']._fields['available_qty']
        self.assertIn('No se totaliza', campo.help)
        vistas = self.env['forum.reorder.shortfall.group'].get_views([(False, 'list')])
        self.assertIn('No se totaliza', vistas['models']['forum.reorder.shortfall.group']
                      ['available_qty']['help'])
