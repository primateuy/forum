"""Regularización de las entregas de franquicia trabadas (diciembre 2026).

Se corre con ``odoo-bin shell``, no se importa desde el módulo:

    FRA_APLICAR=0 FRA_ALMACEN=Cordon odoo-bin shell -c <conf> -d <base> --no-http < este_archivo

Variables de entorno:
    FRA_APLICAR   1 = valida y confirma entrega por entrega. 0 (default) = sólo informa.
    FRA_ALMACEN   texto del nombre del almacén (ilike). Vacío = todos.
    FRA_LIMITE    tope de entregas en esta corrida (default 100000).
    FRA_SEGUNDOS  tope de tiempo en segundos (default 3h); corta limpio y se retoma.
    FRA_CSV       ruta del CSV de resultado (default /tmp/fra_regularizacion.csv).

Decisiones de Forum (Diego, 22-12-2026): se valida todo aunque el stock quede negativo; el asiento
va con la fecha del pedido de venta; no se emite e-Remito; la validación por SMS queda apagada;
las cantidades mal tecleadas se corrigen contra el ticket (tabla CORRECCIONES).
"""
import csv
import os
import time

from odoo import fields

# (entrega, código del producto, cantidad que tiene hoy, cantidad a entregar)
# Se cargó el precio en el campo cantidad: 1 prenda a $1.290 quedó como 1.290 prendas a $1.
# NO están acá las tres cuyo ticket se reembolsó con la misma cantidad (017/OUT/02414,
# 024/OUT/01615, 019/OUT/00455): la devolución ya ENTRÓ esas unidades al stock, así que se
# entregan completas para que el ticket y su reembolso se compensen.
CORRECCIONES = [
    # Tienda/2316 (4.470 x $1) y su «devolución» Tienda/2379 (4.470 x -$1) se anulan entre sí;
    # el ambo vendido de verdad es Tienda/2380 (SO_FRA2384, 1 x $4.470), que no se toca.
    ("014/OUT/02355", "507400000000", 4470, 0),
    ("014/OUT/02424", "507400000000", 4470, 0),
    ("014/OUT/00818", "507400000000", 1890, 1),
    ("025/OUT/00987", "6365028002000007", 1200, 1),
]
# NO se corrigen (se entregan completas): su reembolso en el PDV ya devolvió la misma
# cantidad al local con una recepción hecha, así que entregar completo deja el neto en 0.
# Corregirlas a 1 dejaría stock fantasma (verificado en prod 22-12-2026, ticket 3859):
#   017/OUT/02414 1290  <- 017/IN/00313   (Maldonado, el caso del ticket 3859)
#   024/OUT/01615 1221  <- 024/IN/00286
#   019/OUT/00455  150  <- 019/IN/00259
#   019/OUT/00714  199  <- 019/IN/00259
#   013/OUT/00832 1010  <- 013/IN/00272
#   027/OUT/01430 199+199 <- 027/IN/00219
#   027/OUT/01549 199+199 <- 027/IN/00228

aplicar = os.environ.get("FRA_APLICAR") == "1"
almacen = os.environ.get("FRA_ALMACEN", "").strip()
limite = int(os.environ.get("FRA_LIMITE", "100000"))
segundos = int(os.environ.get("FRA_SEGUNDOS", str(3 * 3600)))
ruta_csv = os.environ.get("FRA_CSV", "/tmp/fra_regularizacion.csv")

Picking = env["stock.picking"].sudo()  # noqa: F821 - env lo da odoo-bin shell
dominio = Picking._franquicia_dominio_pendientes()
if almacen:
    dominio.append(("picking_type_id.warehouse_id.name", "ilike", almacen))
pickings = Picking.search(dominio, order="id", limit=limite)

print(f"== Entregas pendientes{' en ' + almacen if almacen else ''}: {len(pickings)}")
resumen = {}
for p in pickings:
    clave = (p.picking_type_id.warehouse_id.name, p.state)
    resumen[clave] = resumen.get(clave, 0) + 1
for (wh, estado), cant in sorted(resumen.items()):
    print(f"   {wh:<40} {estado:<10} {cant:>6}")

# Correcciones: se resuelven a ids de movimiento y se verifica que la cantidad siga igual.
cantidades, bloqueadas = {}, set()
for nombre, codigo, actual, nueva in CORRECCIONES:
    moves = env["stock.move"].sudo().search([  # noqa: F821
        ("picking_id.name", "=", nombre), ("product_id.default_code", "=", codigo),
        ("state", "not in", ("done", "cancel")),
    ])
    if len(moves) != 1 or moves.product_uom_qty != actual:
        print(f"!! corrección {nombre} {codigo}: esperaba 1 movimiento con {actual}, hay "
              f"{[(m.id, m.product_uom_qty) for m in moves]} -> la entrega NO se valida")
        bloqueadas.add(nombre)
        continue
    cantidades[moves.id] = nueva
    print(f"   corrección {nombre} {codigo}: {actual} -> {nueva}")

if not aplicar:
    print("== Modo informe (FRA_APLICAR=1 para validar). No se escribió nada.")
    env.cr.rollback()  # noqa: F821
else:
    companias = env["res.company"].sudo().search([("stock_move_sms_validation", "=", True)])  # noqa: F821
    if companias:
        companias.write({"stock_move_sms_validation": False})
        print(f"   SMS de validación apagado en: {', '.join(companias.mapped('name'))}")
    env.cr.commit()  # noqa: F821

    inicio = time.monotonic()
    hechas = fallidas = salteadas = 0
    with open(ruta_csv, "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["entrega", "almacen", "pedido", "fecha_contable", "estado_antes",
                      "resultado", "unidades", "segundos", "detalle"])
        for picking in pickings:
            if time.monotonic() - inicio > segundos:
                print("== Tope de tiempo: se corta acá; volver a correr para seguir.")
                break
            antes = picking.state
            fecha = fields.Date.to_date(picking.sale_id.date_order)
            t0 = time.monotonic()
            if picking.name in bloqueadas:
                salteadas += 1
                resultado, detalle = "salteada", "corrección no coincide"
            else:
                propias = {k: v for k, v in cantidades.items() if k in picking.move_ids.ids}
                error = picking._franquicia_validar_entrega(cantidades=propias, fecha_contable=fecha)
                env.cr.commit()  # noqa: F821
                if error:
                    fallidas += 1
                    resultado = "error"
                    detalle = (picking.message_ids[:1].body or "")[:300]
                else:
                    hechas += 1
                    resultado, detalle = picking.state, ""
            unidades = sum(picking.move_ids.filtered(lambda m: m.state == "done").mapped("quantity"))
            out.writerow([picking.name, picking.picking_type_id.warehouse_id.name, picking.sale_id.name,
                          fecha, antes, resultado, unidades, round(time.monotonic() - t0, 2), detalle])
            total = hechas + fallidas + salteadas
            if total % 100 == 0:
                fh.flush()
                print(f"   {total} procesadas ({hechas} ok, {fallidas} error) "
                      f"{round(time.monotonic() - inicio)} s")
    print(f"== Fin: {hechas} validadas/canceladas, {fallidas} con error, {salteadas} salteadas, "
          f"{round(time.monotonic() - inicio)} s. Detalle en {ruta_csv}")
