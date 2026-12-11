# -*- coding: utf-8 -*-
"""Faltantes en origen vistos por grupo, y separados por motivo (Forum, 11-12-2026).

El conflicto de stock es uno por (producto, almacén origen), pero la lista de reglas lo
muestra repartido en tantas filas como sucursales lo pidan: 36 filas para entender que
faltan 841 unidades. Acá eso es un renglón.

Y el motivo importa: de las ~756 mil reglas no cumplibles de la base real, el 75 % lo son
porque el origen está en CERO, donde ningún criterio de distribución puede hacer nada.
Mezclarlas con las parciales deja al usuario eligiendo criterio sobre reglas que el criterio
no puede resolver.
"""
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'forum_reposicion')
class TestFaltantePorGrupo(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        Almacen = cls.env['stock.warehouse']
        cls.central = Almacen.create({'name': 'Central grupos', 'code': 'GCE'})
        cls.tienda1 = Almacen.create({'name': 'Tienda grupos 1', 'code': 'GT1',
                                      'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        cls.tienda2 = Almacen.create({'name': 'Tienda grupos 2', 'code': 'GT2',
                                      'resupply_wh_ids': [(6, 0, cls.central.ids)]})
        rutas = (cls.tienda1.resupply_route_ids | cls.tienda2.resupply_route_ids).ids
        Producto = cls.env['product.product']
        cls.en_cero, cls.parcial, cls.cubierto = Producto.create([
            {'name': nombre, 'type': 'product', 'route_ids': [(6, 0, rutas)]}
            for nombre in ('Cero grupos', 'Parcial grupos', 'Cubierto grupos')])
        Quant = cls.env['stock.quant']
        # en_cero: nada en el origen. parcial: 15 para dos reglas que piden 10 cada una.
        # cubierto: de sobra.
        Quant._update_available_quantity(cls.parcial, cls.central.lot_stock_id, 15)
        Quant._update_available_quantity(cls.cubierto, cls.central.lot_stock_id, 100)

        Orderpoint = cls.env['stock.warehouse.orderpoint']
        cls.reglas = Orderpoint.create([{
            'product_id': producto.id, 'warehouse_id': tienda.id,
            'location_id': tienda.lot_stock_id.id, 'trigger': 'manual',
            'product_min_qty': 10, 'product_max_qty': 10,
        } for producto in (cls.en_cero, cls.parcial, cls.cubierto)
            for tienda in (cls.tienda1, cls.tienda2)])
        cls.Grupo = cls.env['forum.reorder.shortfall.group']

    def _grupo(self, producto):
        return self.Grupo.search([('product_id', '=', producto.id),
                                  ('origin_warehouse_id', '=', self.central.id)])

    # ------------------------------------------------------------------ estados

    def test_los_tres_estados_se_clasifican_por_el_stock_del_origen(self):
        self.Grupo._forum_refrescar()
        self.assertEqual(self._grupo(self.en_cero).estado, 'sin_stock',
                         "origen en cero: no hay nada que repartir")
        self.assertEqual(self._grupo(self.parcial).estado, 'parcial',
                         "hay stock, pero no para las dos reglas")
        self.assertEqual(self._grupo(self.cubierto).estado, 'cubierto')

    def test_el_renglon_resume_las_reglas_del_grupo(self):
        self.Grupo._forum_refrescar()
        grupo = self._grupo(self.parcial)
        self.assertEqual(len(grupo), 1, "un solo renglón para las dos reglas")
        self.assertEqual(grupo.orderpoint_count, 2)
        self.assertEqual(grupo.demand_qty, 20, "lo que piden las dos juntas")
        self.assertEqual(grupo.available_qty, 15)
        self.assertEqual(grupo.shortfall_qty, 5, "el faltante es del grupo, no de una fila")
        self.assertEqual(grupo.coverage_rate, 75.0)

    def test_el_grupo_cubierto_no_tiene_faltante_ni_cobertura_inflada(self):
        self.Grupo._forum_refrescar()
        grupo = self._grupo(self.cubierto)
        self.assertEqual(grupo.shortfall_qty, 0)
        self.assertEqual(grupo.coverage_rate, 100.0,
                         "100 disponibles contra 20 pedidos sigue siendo cobertura completa")

    def test_refrescar_dos_veces_no_duplica_renglones(self):
        self.Grupo._forum_refrescar()
        primero = self.Grupo.search_count([])
        self.Grupo._forum_refrescar()
        self.assertEqual(self.Grupo.search_count([]), primero)
        self.assertEqual(len(self._grupo(self.parcial)), 1)

    def test_el_refresco_sigue_al_stock(self):
        self.Grupo._forum_refrescar()
        self.assertEqual(self._grupo(self.en_cero).estado, 'sin_stock')
        self.env['stock.quant']._update_available_quantity(
            self.en_cero, self.central.lot_stock_id, 20)
        # free_qty es un compute no almacenado y dependiente del contexto de almacén: dentro
        # de una misma transacción queda cacheado desde el primer refresco. En producción no
        # hace falta invalidar porque mover stock y apretar «Actualizar» son dos peticiones
        # HTTP distintas; acá el test hace de dos momentos seguidos en una sola.
        self.env.invalidate_all()
        self.Grupo._forum_refrescar()
        self.assertEqual(self._grupo(self.en_cero).estado, 'cubierto',
                         "repuesto el origen, el conflicto desaparece")

    # ------------------------------------------------------------------ navegación

    def test_ver_reglas_trae_las_n_del_grupo_juntas(self):
        self.Grupo._forum_refrescar()
        accion = self._grupo(self.parcial).action_ver_reglas()
        self.assertEqual(accion['res_model'], 'stock.warehouse.orderpoint')
        encontradas = self.env['stock.warehouse.orderpoint'].search(accion['domain'])
        esperadas = self.reglas.filtered(lambda o: o.product_id == self.parcial)
        self.assertEqual(encontradas, esperadas)
        self.assertEqual(len(encontradas), 2)

    def test_ver_reglas_de_varios_grupos_no_cruza_producto_con_origen(self):
        """Dos grupos distintos no son el producto cartesiano de sus productos y orígenes."""
        self.Grupo._forum_refrescar()
        grupos = self._grupo(self.parcial) | self._grupo(self.en_cero)
        encontradas = self.env['stock.warehouse.orderpoint'].search(
            grupos.action_ver_reglas()['domain'])
        self.assertEqual(
            encontradas,
            self.reglas.filtered(lambda o: o.product_id in (self.parcial | self.en_cero)))

    def test_distribuir_sobre_un_origen_en_cero_explica_por_que_no(self):
        self.Grupo._forum_refrescar()
        with self.assertRaises(UserError):
            self._grupo(self.en_cero).action_distribuir()
        with self.assertRaises(UserError):
            self._grupo(self.cubierto).action_distribuir()

    def test_distribuir_un_parcial_abre_el_wizard_con_sus_reglas(self):
        self.Grupo._forum_refrescar()
        accion = self._grupo(self.parcial).action_distribuir()
        self.assertEqual(accion['res_model'], 'forum.reorder.distribution.wizard')
        esperadas = self.reglas.filtered(lambda o: o.product_id == self.parcial)
        self.assertEqual(sorted(accion['context']['active_ids']), sorted(esperadas.ids))

    # ------------------------------------------------------------------ filtros de la lista

    def test_el_motivo_separa_lo_que_el_criterio_puede_resolver(self):
        Orderpoint = self.env['stock.warehouse.orderpoint']
        del_cero = self.reglas.filtered(lambda o: o.product_id == self.en_cero)
        del_parcial = self.reglas.filtered(lambda o: o.product_id == self.parcial)
        self.assertEqual(set(del_cero.mapped('origin_shortfall_kind')), {'sin_stock'})
        self.assertEqual(set(del_parcial.mapped('origin_shortfall_kind')), {'parcial'})
        self.assertFalse(any(
            self.reglas.filtered(lambda o: o.product_id == self.cubierto)
            .mapped('origin_shortfall_kind')))

        sin_stock = Orderpoint.search([('origin_shortfall_kind', '=', 'sin_stock'),
                                       ('id', 'in', self.reglas.ids)])
        parciales = Orderpoint.search([('origin_shortfall_kind', '=', 'parcial'),
                                       ('id', 'in', self.reglas.ids)])
        self.assertEqual(sin_stock, del_cero)
        self.assertEqual(parciales, del_parcial)
        # Y la unión de los dos motivos es exactamente el filtro de "no cumplibles", que se
        # mantiene para no romper los favoritos guardados.
        no_cumplibles = Orderpoint.search([('origin_stock_warning', '=', True),
                                           ('id', 'in', self.reglas.ids)])
        self.assertEqual(no_cumplibles, del_cero | del_parcial)

    def test_filtrar_por_motivo_vacio_devuelve_las_cumplibles(self):
        Orderpoint = self.env['stock.warehouse.orderpoint']
        cumplibles = Orderpoint.search([('origin_shortfall_kind', '=', False),
                                        ('id', 'in', self.reglas.ids)])
        self.assertEqual(cumplibles,
                         self.reglas.filtered(lambda o: o.product_id == self.cubierto))

    def test_recalcular_el_faltante_tambien_refresca_los_grupos(self):
        """Las dos vistas de la misma foto se refrescan juntas, para no contradecirse."""
        self.Grupo.search([]).unlink()
        self.env['stock.warehouse.orderpoint'].action_recompute_origin_shortfall()
        self.assertTrue(self._grupo(self.parcial))
        self.assertEqual(self._grupo(self.parcial).shortfall_qty, 5)

    # ------------------------------------------------------------------ ordenar sin stock

    def test_ordenar_con_el_origen_en_cero_avisa_en_vez_de_pedir_criterio(self):
        """Elegir cómo repartir cero unidades es hacer tres clics para no llegar a nada."""
        reglas = self.reglas.filtered(lambda o: o.product_id == self.en_cero)
        res = reglas.action_replenish()
        self.assertEqual(res.get('tag'), 'display_notification')
        params = res['params']
        self.assertEqual(params['type'], 'warning')
        self.assertTrue(params['sticky'], "hay que poder leerlo con calma")
        # Dice qué reponer y dónde, que es la única acción posible.
        self.assertIn(self.en_cero.display_name, params['message'])
        self.assertIn(self.central.display_name, params['message'])
        self.assertIn('2', params['message'], "cuántas reglas quedaron sin abastecer")
        self.assertFalse(self._moves(self.en_cero), "no se ordenó nada")

    def test_si_algo_se_puede_repartir_sigue_abriendo_el_criterio(self):
        """El aviso sólo corta cuando NO hay nada que repartir en ningún grupo."""
        mixtas = self.reglas.filtered(
            lambda o: o.product_id in (self.en_cero | self.parcial))
        res = mixtas.action_replenish()
        self.assertEqual(res.get('res_model'), 'forum.reorder.distribution.wizard',
                         "con un grupo parcial en el pedido, el criterio sí sirve")

    def _moves(self, producto):
        return self.env['stock.move'].search([('product_id', '=', producto.id)])
