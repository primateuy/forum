#!/usr/bin/env python3
"""
0.4 y 0.5 — Los dos listados que decide Forum, no el script.

0.4  Variantes almacenables sin cluster. Ninguna regla por categoría las alcanza, así que su
     mínimo y su máximo salen sólo de lo que alguien haya cargado a mano. El cluster lo
     asigna Forum: el script NO lo inventa. Sale con stock, ventas de los últimos 90 días y
     reglas existentes, que es lo que hace falta para decidir.

0.5  Reglas con múltiplo 0. Se arreglan solas en la Fase 1, cuando toda regla herede el
     múltiplo del producto. Acá sólo se listan para tener el antes.

Este script NO escribe nada en la base, ni siquiera con --aplicar: sólo exporta.

Uso
---
    python3 listar_pendientes_forum.py --db o17_forum --config ../../../forum.conf \
        --salida ../../../../"Claude outputs"/fase0
"""

import csv
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from _comun import correr, parser_base, tabla, titulo  # noqa: E402


def ventas_por_producto(env, dias):
    """{product_id: unidades} vendidas por PDV en la ventana, sin las líneas rotas."""
    desde = date.today() - timedelta(days=dias)
    env.cr.execute("""
        SELECT pol.product_id, sum(pol.qty)
          FROM pos_order_line pol
          JOIN pos_order po ON po.id = pol.order_id
         WHERE po.date_order >= %s
           AND po.state IN ('paid', 'done', 'invoiced')
           AND pol.qty < 1000000
         GROUP BY pol.product_id
    """, [desde])
    return dict(env.cr.fetchall())


def stock_por_producto(env, ids):
    """{product_id: unidades} en ubicaciones internas."""
    if not ids:
        return {}
    env.cr.execute("""
        SELECT sq.product_id, sum(sq.quantity)
          FROM stock_quant sq JOIN stock_location sl ON sl.id = sq.location_id
         WHERE sq.product_id IN %s AND sl.usage = 'internal'
         GROUP BY sq.product_id
    """, [tuple(ids)])
    return dict(env.cr.fetchall())


def sin_cluster(env, salida, dias):
    titulo("0.4 — Variantes activas sin cluster")
    productos = env["product.product"].search([
        ("active", "=", True),
        ("warehouse_group_id", "=", False),
        ("product_tmpl_id.active", "=", True),
    ])
    almacenables = productos.filtered(lambda p: p.type == "product")
    print("  Variantes activas sin cluster: %s" % len(productos))
    print("  De ésas, almacenables: %s" % len(almacenables))

    ventas = ventas_por_producto(env, dias)
    stock = stock_por_producto(env, almacenables.ids)
    reglas = {}
    if almacenables:
        env.cr.execute("""
            SELECT product_id, count(*) FROM stock_warehouse_orderpoint
             WHERE product_id IN %s AND active GROUP BY product_id
        """, [tuple(almacenables.ids)])
        reglas = dict(env.cr.fetchall())

    filas = []
    for producto in almacenables:
        filas.append([
            producto.id,
            producto.default_code or "",
            producto.name,
            producto.categ_id.complete_name,
            round(stock.get(producto.id, 0.0), 2),
            round(ventas.get(producto.id, 0.0), 2),
            reglas.get(producto.id, 0),
            producto.product_tmpl_id.mutiplos_distribucion,
        ])

    por_categoria = {}
    for fila in filas:
        por_categoria[fila[3]] = por_categoria.get(fila[3], 0) + 1
    titulo("  Por categoría (las 15 primeras)")
    tabla(["categoría", "variantes"],
          sorted(por_categoria.items(), key=lambda x: -x[1])[:15])

    con_venta = [f for f in filas if f[5] > 0]
    con_stock = [f for f in filas if f[4] > 0]
    con_regla = [f for f in filas if f[6] > 0]
    print("\n  Con venta en %s días: %s   con stock: %s   con alguna regla: %s" % (
        dias, len(con_venta), len(con_stock), len(con_regla)))

    titulo("  Las 15 de más venta (son las que más urge clasificar)")
    tabla(["id", "código", "producto", "stock", "ventas %sd" % dias, "reglas"],
          [[f[0], f[1], f[2][:40], f[4], f[5], f[6]]
           for f in sorted(filas, key=lambda f: -f[5])[:15]])

    ruta = os.path.join(salida, "0.4-variantes-sin-cluster.csv")
    with open(ruta, "w", newline="", encoding="utf-8") as fh:
        escritor = csv.writer(fh)
        escritor.writerow(["id", "codigo", "producto", "categoria", "stock_interno",
                           "ventas_%s_dias" % dias, "reglas_activas",
                           "multiplo_distribucion"])
        escritor.writerows(filas)
    print("\n  CSV: %s" % ruta)


def multiplo_cero(env, salida):
    titulo("0.5 — Reglas con múltiplo 0")
    reglas = env["stock.warehouse.orderpoint"].with_context(active_test=False).search(
        [("qty_multiple", "=", 0)])
    activas = reglas.filtered("active")
    print("  Reglas con múltiplo 0: %s (activas %s)" % (len(reglas), len(activas)))
    print("  Productos distintos: %s   almacenes: %s" % (
        len(set(reglas.mapped("product_id").ids)),
        len(set(reglas.mapped("warehouse_id").ids))))

    por_multiplo_producto = {}
    for regla in reglas:
        valor = regla.product_id.product_tmpl_id.mutiplos_distribucion
        por_multiplo_producto[valor] = por_multiplo_producto.get(valor, 0) + 1
    titulo("  Qué múltiplo van a heredar en la Fase 1")
    tabla(["múltiplo del producto", "reglas"],
          sorted(por_multiplo_producto.items()))

    filas = [[r.id, r.active, r.warehouse_id.code or r.warehouse_id.name,
              r.product_id.default_code or "", r.product_id.name,
              r.product_min_qty, r.product_max_qty, r.qty_to_order,
              r.product_id.product_tmpl_id.mutiplos_distribucion]
             for r in reglas]
    ruta = os.path.join(salida, "0.5-reglas-multiplo-cero.csv")
    with open(ruta, "w", newline="", encoding="utf-8") as fh:
        escritor = csv.writer(fh)
        escritor.writerow(["regla", "activa", "almacen", "codigo", "producto", "minimo",
                           "maximo", "a_pedir", "multiplo_del_producto"])
        escritor.writerows(filas)
    print("\n  CSV: %s" % ruta)


def trabajo(env, args):
    os.makedirs(args.salida, exist_ok=True)
    sin_cluster(env, args.salida, args.dias)
    multiplo_cero(env, args.salida)
    print("\n  (Este script no escribe en la base.)")


def main():
    parser = parser_base(__doc__)
    parser.add_argument("--salida", default=".", help="Carpeta donde dejar los CSV")
    parser.add_argument("--dias", type=int, default=90,
                        help="Ventana de ventas del listado 0.4")
    args = parser.parse_args()
    correr(args, lambda env: trabajo(env, args))


if __name__ == "__main__":
    main()
