import contextlib
import csv
import glob
import io
import os
import tempfile
from datetime import datetime

from odoo.tests import TransactionCase

from odoo.addons.pos_sale_order_sync.scripts import comun

from . import test_validar_entregas_franquicia as base


def a_las(hora, minuto=0):
    """Reloj fijo, en hora de Uruguay."""
    return lambda: comun.ZONA.localize(datetime(2026, 12, 29, hora, minuto))


class TransaccionTest(comun.Transaccion):
    """Los modos de verdad guardan y deshacen la transacción entera: en un test romperían la base.

    Acá cada unidad es un savepoint. «Guardar» lo suelta; en el modo prueba, lo deshace.
    """

    prueba = False
    recuerda = {}  # {transacción: ¿quedó?}: en un test son todas la misma transacción de la base
    al_guardar = None  # (antes, después): para cortar justo ahí
    contesta = True  # la base contesta si quedó guardada

    def __init__(self, env):
        super().__init__(env)
        self.abierta, self.numero = False, None

    def empezar(self):
        self.env.flush_all()
        self.env.cr.execute("SAVEPOINT unidad_3859")
        self.abierta, self.numero = True, None
        super().empezar()

    def guardar(self):
        antes, despues = self.al_guardar or (None, None)
        if antes:
            raise antes
        self.asentar()
        if self.prueba:
            self.deshacer()
        else:
            self.env.cr.execute("RELEASE SAVEPOINT unidad_3859")
            self.abierta = False
            if self.numero:
                self.recuerda[self.numero] = True
        if despues:
            raise despues

    def deshacer(self):
        if self.abierta:
            self.env.clear()
            self.env.cr.precommit.clear()
            self.env.cr.execute("ROLLBACK TO SAVEPOINT unidad_3859")
            self.abierta = False

    def identificar(self):
        self.numero = len(self.recuerda) + 1
        self.recuerda[self.numero] = False
        return self.numero

    def quedo_guardada(self, numero):
        return self.recuerda.get(numero) if self.contesta else None

    def terminar(self):
        self.env.flush_all()


class TransaccionTestPrueba(TransaccionTest):
    prueba = True


class ComunScripts(TransactionCase):
    """Base de los tests de los scripts: los corre como por consola, sin guardar en la base."""

    PREFIJO = None
    principal = None

    _pedido_lineas = base.TestValidarEntregasFranquicia._pedido_lineas
    _ticket = base.TestValidarEntregasFranquicia._ticket
    _en_stock = base.TestValidarEntregasFranquicia._en_stock
    _fechas_asientos = base.TestValidarEntregasFranquicia._fechas_asientos

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        carpeta = tempfile.TemporaryDirectory(prefix="odoo_3859_")
        cls.addClassCleanup(carpeta.cleanup)
        cls.raiz = carpeta.name
        cls.company = cls.env.company
        cls.categ = cls.env["product.category"].create({
            "name": "Test 3859 FIFO", "property_cost_method": "fifo", "property_valuation": "real_time",
        })
        cls.product, cls.otro, cls.tercero = cls.env["product.product"].create([{
            "name": f"Producto 3859 {i}", "default_code": f"T3859-{i}", "detailed_type": "product",
            "categ_id": cls.categ.id, "standard_price": 100.0, "list_price": 100.0,
        } for i in range(3)])
        cls.partner = cls.env["res.partner"].create({"name": "Franquicia test", "phone": "099000000"})
        # Un almacén propio: los demás de la base no participan.
        cls.warehouse = cls.env["stock.warehouse"].create({
            "name": "Tienda 3859", "code": "T3859", "company_id": cls.company.id,
        })
        cls.stock = cls.warehouse.lot_stock_id
        cls.warehouse.out_type_id.return_picking_type_id = cls.warehouse.in_type_id
        cls.warehouse.in_type_id.return_picking_type_id = cls.warehouse.out_type_id

    def setUp(self):
        super().setUp()
        self.salida = tempfile.mkdtemp(dir=self.raiz)
        self.texto = ""

    def _venta(self, lineas, cuando, ticket=True):
        """Pedido sin validar, como los acumulados. ``cuando``: hora UTC de la venta."""
        order = self._pedido_lineas(lineas)
        if ticket:
            self._ticket(order)
        order.date_order = cuando
        entrega = order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        return entrega, order.picking_ids - entrega

    def correr(self, modo, ahora=None, **opciones):
        entorno = {f"{self.PREFIJO}_SALIDA": self.salida, f"{self.PREFIJO}_MODO": modo}
        entorno.update({f"{self.PREFIJO}_{k.upper()}": str(v) for k, v in opciones.items() if v is not None})
        crear_tx = TransaccionTestPrueba if modo == "prueba" else TransaccionTest
        pantalla = io.StringIO()
        self.env.flush_all()
        try:
            with contextlib.redirect_stdout(pantalla):
                if modo != "informe":
                    return type(self).principal(self.env, entorno, ahora or a_las(22, 45), crear_tx)
                # Dentro de un savepoint: al deshacerlo, la transacción del test vuelve a admitir escrituras.
                self.env.cr.execute("SAVEPOINT informe_3859")
                try:
                    return type(self).principal(self.env, entorno, ahora, crear_tx)
                finally:
                    self.env.cr.execute("ROLLBACK TO SAVEPOINT informe_3859")
        except KeyboardInterrupt:  # como hace comun.ejecutar
            raise comun.Freno("interrumpida desde el teclado") from None
        finally:
            self.texto = pantalla.getvalue()

    def csv(self, patron):
        """Filas del último CSV cuyo nombre termina así."""
        rutas = sorted(glob.glob(os.path.join(self.salida, f"*{patron}.csv")), key=os.path.getmtime)
        self.assertTrue(rutas, f"no hay ningún CSV {patron}")
        self.ruta = rutas[-1]
        with open(self.ruta, newline="", encoding="utf-8") as archivo:
            return list(csv.DictReader(archivo))

    def frena(self, texto, modo, **opciones):
        with self.assertRaisesRegex(comun.Freno, texto):
            self.correr(modo, **opciones)
