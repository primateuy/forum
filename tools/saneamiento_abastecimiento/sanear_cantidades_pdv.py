#!/usr/bin/env python3
"""
0.1 y 0.2 — Las líneas de PDV con un código de barras en la celda de cantidad.

Qué arregla
-----------
Un cajero con el cursor en la celda de cantidad pasa el lector por la bolsa: la línea sale
con 9.065.002.026.000 unidades a precio cero, el ticket cierra bien y nadie se entera. La
venta descarga esa cantidad de la sucursal, el quant queda en rojo por miles de millones y
la regla de reabastecimiento pide exactamente eso.

El script, para cada línea rota:

  1. corrige la cantidad de la línea de PDV (por defecto a 1: la bolsa se entregó);
  2. corrige la línea del movimiento de stock ya validado, que es lo que devuelve las
     unidades fantasma al quant. Lo hace con el ORM —`stock.move.line.write`—, que para un
     movimiento hecho deshace el asiento de stock viejo y aplica el nuevo; no se toca
     ninguna tabla a mano;
  3. deja la demanda (`product_uom_qty`) del movimiento igual a lo que de verdad salió;
  4. recalcula la cantidad a pedir de las reglas de esos productos, que es el control 0.2.

Qué NO toca, y por qué
----------------------
* Las facturas. Las 25 órdenes están facturadas y el CFE ya se emitió. Como el precio
  unitario es 0, el importe de la factura no cambia: lo que queda mal es la cantidad
  impresa. Corregir un asiento publicado es otra decisión, y es de Forum.
* Las capas de valoración de inventario. Dos de ellas tienen costo distinto de cero y
  generaron asientos publicados por ~37 millones. El script los lista para que se decidan
  aparte: revertirlos es un asiento contable, no un arreglo de stock.
* Los quants negativos que quedan después de la corrección. Son el negativo real de la
  sucursal, anterior a esto; el ajuste físico lo decide Forum (Fase 0, fuera de alcance).

Qué se aplicó en Forum, y qué no (decisión de Diego, 14/12/2026)
----------------------------------------------------------------
Se corrió con --solo-recalculo: se recalcularon las reglas y nada más.

El motivo es que corregir el stock no hace falta para que la reposición funcione. Con el
pronóstico negativo valiendo cero (punto 0.8), las 21 reglas por encima del tope pasan de
hasta 18.795.032.010.284 a 1.200 o menos con sólo recalcularlas, sin tocar un quant y sin
generar una sola capa de valoración.

Y corregir el stock no es gratis: escribir la cantidad de una línea de un movimiento ya
hecho hace que `stock_account` arme una capa de valoración de corrección. Dos de los
movimientos (021/POS/00229 y 031/POS/01127) tienen costo 3,48 en vez de 0, así que la
corrección publica 4 asientos por 36.992.462,64 en el diario «Valuación de inventario».
Es el espejo correcto de lo que salió mal en octubre, pero es contabilidad y la decide
Forum.

Lo que queda pendiente, entonces: las 29 líneas de PDV siguen diciendo miles de millones,
los movimientos también, y los quants sigue en rojo por esa cantidad. El día que Forum
decida corregirlo, este mismo script lo hace sin --solo-recalculo.

Uso
---
    python3 sanear_cantidades_pdv.py --db o17_forum --config ../../../forum.conf
    python3 sanear_cantidades_pdv.py --db o17_forum --config ../../../forum.conf \
        --umbral 10000 --solo-recalculo --aplicar

Opciones propias:
    --umbral N         cantidad a partir de la cual una línea se considera rota (1.000.000).
                       En Forum el corte correcto es 10000: es el tope, y entre 10.000 y
                       1.000.000 no hay ninguna venta legítima (la más alta es una «Seña de
                       producto» de 4.000).
    --qty N            cantidad con la que se corrige cada línea (1).
    --solo-recalculo   no toca datos: sólo recalcula las reglas.
"""

import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from _comun import correr, miles, parser_base, tabla, titulo  # noqa: E402

# Por debajo de este umbral ya no se puede distinguir a ojo un código de barras de una venta
# grande, así que el informe lo muestra aparte en vez de corregirlo solo.
UMBRAL_INFORME = 1000.0


def _pickings_de(env, orden):
    """Las operaciones de stock de una orden de PDV.

    Dos formas, porque Forum usa las dos: la operación por orden
    (`stock_picking.pos_order_id`) cuando la caja entrega en el momento, y la operación por
    SESIÓN —`origin` = nombre de la sesión, sin `pos_order_id`— que Odoo arma al cerrar la
    caja. Las franquicias caen siempre en la segunda.
    """
    pickings = env["stock.picking"].search([("pos_order_id", "=", orden.id)])
    if not pickings and orden.session_id:
        pickings = env["stock.picking"].search(
            [("origin", "=", orden.session_id.name), ("pos_order_id", "=", False)])
    return pickings


def detectar(env, umbral):
    """[{linea, orden, movimiento}] para cada línea por encima del umbral."""
    lineas = env["pos.order.line"].search([("qty", ">", umbral)], order="qty desc")
    detalle = []
    for linea in lineas:
        pickings = _pickings_de(env, linea.order_id)
        movimientos = pickings.move_ids.filtered(
            lambda m, l=linea: m.product_id == l.product_id and m.state == "done")
        detalle.append({"linea": linea, "movimiento": movimientos})
    return detalle


def informar_lineas(detalle):
    titulo("1. Líneas de PDV con la cantidad en forma de código de barras")
    filas = []
    for d in detalle:
        linea = d["linea"]
        movimiento = d["movimiento"]
        filas.append([
            linea.id,
            linea.order_id.name,
            linea.order_id.state,
            linea.product_id.default_code or "",
            miles(linea.qty),
            linea.price_unit,
            movimiento and ", ".join(str(m.id) for m in movimiento) or "SIN MOVIMIENTO",
        ])
    tabla(["línea", "orden", "estado", "SKU", "cantidad", "precio", "movimiento"], filas)
    print("\n  Total: %s líneas, %s órdenes, %s productos." % (
        len(detalle),
        len({d["linea"].order_id.id for d in detalle}),
        len({d["linea"].product_id.id for d in detalle}),
    ))


def correcciones_por_movimiento(detalle, qty_nueva):
    """{movimiento: cantidad corregida} y las líneas sin movimiento."""
    por_movimiento = {}
    huerfanas = []
    for d in detalle:
        if not d["movimiento"]:
            huerfanas.append(d["linea"])
            continue
        if len(d["movimiento"]) > 1:
            # Nunca pasó en Forum, pero si pasara hay que mirarlo a mano antes de tocar nada.
            huerfanas.append(d["linea"])
            continue
        movimiento = d["movimiento"]
        por_movimiento.setdefault(movimiento, []).append(d["linea"])
    resultado = {}
    for movimiento, lineas in por_movimiento.items():
        sobrante = sum(l.qty for l in lineas) - qty_nueva * len(lineas)
        resultado[movimiento] = {
            "lineas": lineas,
            "nueva": movimiento.quantity - sobrante,
            "devuelve": sobrante,
        }
    return resultado, huerfanas


def informar_movimientos(correcciones, huerfanas):
    titulo("2. Movimientos de stock a corregir")
    filas = []
    for movimiento, datos in sorted(correcciones.items(), key=lambda x: -x[1]["devuelve"]):
        filas.append([
            movimiento.id,
            movimiento.reference,
            movimiento.location_id.complete_name,
            miles(movimiento.quantity),
            miles(datos["nueva"]),
            miles(datos["devuelve"]),
            len(movimiento.move_line_ids),
        ])
    tabla(["movim.", "referencia", "ubicación origen", "cantidad hoy", "queda en",
           "devuelve", "líneas"], filas)
    if huerfanas:
        print("\n  ⚠ %s línea(s) sin un movimiento único: %s" % (
            len(huerfanas), ", ".join(str(l.id) for l in huerfanas)))
        print("    Se corrige la línea de PDV igual, pero el stock hay que mirarlo a mano.")


def informar_quants(env, correcciones):
    titulo("3. Quants que se corrigen")
    por_clave = {}
    for movimiento, datos in correcciones.items():
        clave = (movimiento.product_id, movimiento.location_id)
        por_clave[clave] = por_clave.get(clave, 0.0) + datos["devuelve"]
    filas = []
    for (producto, ubicacion), devuelve in sorted(por_clave.items(), key=lambda x: -x[1]):
        quant = env["stock.quant"].search([
            ("product_id", "=", producto.id), ("location_id", "=", ubicacion.id)], limit=1)
        actual = quant.quantity if quant else 0.0
        filas.append([
            producto.default_code or producto.id,
            ubicacion.complete_name,
            miles(actual),
            miles(devuelve),
            miles(actual + devuelve),
        ])
    tabla(["SKU", "ubicación", "quant hoy", "devuelve", "queda en"], filas)
    print("\n  El quant que queda en negativo después de esto es el negativo real de la")
    print("  sucursal, anterior al código de barras. Su ajuste físico lo decide Forum.")


def informar_reglas(env, productos, titulo_texto):
    titulo(titulo_texto)
    reglas = env["stock.warehouse.orderpoint"].search([
        ("product_id", "in", productos.ids), ("qty_to_order", ">", UMBRAL_INFORME)],
        order="qty_to_order desc")
    filas = [[r.id, r.warehouse_id.code or r.warehouse_id.name,
              r.product_id.default_code or r.product_id.id,
              miles(r.qty_to_order), r.product_min_qty, r.product_max_qty, r.qty_multiple]
             for r in reglas[:30]]
    tabla(["regla", "almacén", "SKU", "a pedir", "mín", "máx", "múlt."], filas)
    altas = env["stock.warehouse.orderpoint"].search_count([("qty_to_order", ">", 1000000)])
    print("\n  Reglas en TODA la base con cantidad a pedir > 1.000.000: %s" % altas)
    return altas


def informar_colaterales(env, detalle):
    titulo("4. Lo que este script NO toca (hay que decidirlo aparte)")
    ordenes = {d["linea"].order_id for d in detalle}
    facturadas = [o for o in ordenes if o.account_move]
    print("\n  Facturas publicadas con la cantidad rota: %s de %s órdenes." % (
        len(facturadas), len(ordenes)))
    print("  El precio unitario es 0, así que el importe de la factura no cambia; lo que")
    print("  queda mal impreso es la cantidad. Corregir un CFE ya emitido es otra decisión.")

    movimientos = env["stock.move"].browse(
        sorted({m.id for d in detalle for m in d["movimiento"]}))
    capas = env["stock.valuation.layer"].search([
        ("stock_move_id", "in", movimientos.ids), ("value", "!=", 0)])
    print("\n  Capas de valoración con valor distinto de cero: %s" % len(capas))
    if capas:
        filas = [[c.id, c.stock_move_id.reference, miles(c.quantity), c.unit_cost,
                  miles(c.value), c.account_move_id.name or "", c.account_move_id.state or ""]
                 for c in capas]
        tabla(["capa", "movimiento", "cantidad", "costo", "valor", "asiento", "estado"], filas)
        print("\n  ⚠ Son asientos de valoración de inventario PUBLICADOS. Corregir el stock")
        print("    no los revierte: eso es un asiento contable y lo decide Forum.")


def informar_umbral_mas_bajo(env, umbral):
    titulo("5. Lo que quedaría afuera con este umbral")
    lineas = env["pos.order.line"].search(
        [("qty", ">", UMBRAL_INFORME), ("qty", "<=", umbral)], order="qty desc")
    if not lineas:
        print("  Ninguna línea entre %s y %s." % (miles(UMBRAL_INFORME), miles(umbral)))
        return
    filas = [[l.id, l.order_id.name, miles(l.qty), l.price_unit,
              l.product_id.default_code or "", l.product_id.name[:38]]
             for l in lineas]
    tabla(["línea", "orden", "cantidad", "precio", "SKU", "producto"], filas)
    print("\n  Las de precio 0 sobre productos de bolsas son códigos de barras escaneados a")
    print("  medias: mismo problema, número más chico. Las de precio 1 son ventas reales")
    print("  cobradas con la cantidad haciendo de importe («Seña de producto» y prendas).")
    print("  Para incluir las primeras: --umbral 1000.")


def _descontar_de_las_lineas(movimiento, devuelve):
    """Reparte el descuento entre las líneas del movimiento, de la más grande a la más chica.

    Odoo parte un movimiento hecho en varias `stock.move.line` según de dónde sacó el stock:
    en Forum son siempre dos, una enorme con el código de barras y un resto de unidades
    reales. No hay una línea «la del barcode»: lo que hay que garantizar es que la suma de
    las líneas baje exactamente en `devuelve`, así que se descuenta en cascada.

    Devuelve [(línea, cantidad nueva)] o None si las líneas no suman el movimiento, que es
    la única situación en la que no se puede decidir sin mirar.
    """
    lineas = movimiento.move_line_ids.sorted(lambda l: -l.quantity)
    if not lineas:
        return None
    if abs(sum(lineas.mapped("quantity")) - movimiento.quantity) > 0.001:
        return None
    pendiente = devuelve
    resultado = []
    for linea in lineas:
        if pendiente <= 0:
            break
        baja = min(pendiente, linea.quantity)
        resultado.append((linea, linea.quantity - baja))
        pendiente -= baja
    if pendiente > 0.001:
        return None
    return resultado


def informar_generado(env, capa_tope, asiento_tope):
    """Lo que la corrección CREA por sí sola, que no es decisión del script.

    Escribir la cantidad de una línea de un movimiento ya hecho hace que `stock_account`
    arme una capa de valoración de corrección, y si el producto se valúa en tiempo real,
    su asiento. Está bien que así sea —el valor que salió mal tiene que volver—, pero es
    un asiento contable y hay que verlo antes de aplicar, no después.
    """
    titulo("8. Lo que la corrección genera por sí sola")
    capas = env["stock.valuation.layer"].search([("id", ">", capa_tope)])
    print("  Capas de valoración de corrección: %s" % len(capas))
    con_valor = capas.filtered(lambda c: c.value)
    if con_valor:
        filas = [[c.id, c.stock_move_id.reference, miles(c.quantity), c.unit_cost,
                  miles(c.value), c.account_move_id.name or "sin asiento"]
                 for c in con_valor]
        tabla(["capa", "movimiento", "cantidad", "costo", "valor", "asiento"], filas)
        print("\n  Valor total que vuelve al inventario: %s" % miles(
            sum(con_valor.mapped("value"))))
    else:
        print("  Ninguna con valor distinto de cero: esos productos tienen costo 0.")
    asientos = env["account.move"].search([("id", ">", asiento_tope)])
    print("\n  Asientos contables nuevos: %s" % len(asientos))
    if asientos:
        filas = [[a.id, a.journal_id.name, a.state, a.date, miles(a.amount_total)]
                 for a in asientos]
        tabla(["asiento", "diario", "estado", "fecha", "importe"], filas)
        print("\n  ⚠ Son asientos de valoración de inventario que nacen de la corrección.")
        print("    Si Forum no los quiere, el saneamiento del stock hay que hacerlo con un")
        print("    ajuste de inventario con fecha de hoy en vez de corrigiendo el pasado.")


def recalcular_reglas(env, detalle):
    """Recalcula las reglas de los productos tocados. Es el control 0.2.

    Alcanza por sí solo para que la reposición deje de pedir miles de millones: con el
    pronóstico negativo valiendo cero (0.8), una regla sin mínimo ni máximo pide 0 y una con
    máximo 1.200 pide 1.200, mire el quant lo que mire. No escribe stock ni genera un solo
    asiento.
    """
    productos = env["product.product"].browse(
        sorted({d["linea"].product_id.id for d in detalle}))
    reglas = env["stock.warehouse.orderpoint"].with_context(active_test=False).search(
        [("product_id", "in", productos.ids)])
    reglas.invalidate_recordset(["qty_on_hand", "qty_forecast", "qty_to_order"])
    reglas._compute_qty_to_order()
    env.flush_all()
    print("  %s reglas de esos %s productos recalculadas." % (len(reglas), len(productos)))
    return reglas


def aplicar(env, detalle, correcciones, qty_nueva):
    titulo("6. Aplicando")
    # Primero el stock: escribir la línea del movimiento hecho es lo que devuelve las
    # unidades al quant (stock_move_line.write deshace el asiento viejo y aplica el nuevo).
    for movimiento, datos in sorted(correcciones.items(), key=lambda x: -x[1]["devuelve"]):
        restar = _descontar_de_las_lineas(movimiento, datos["devuelve"])
        if restar is None:
            print("  ⚠ movimiento %s: las líneas no suman la cantidad del movimiento, "
                  "se saltea el stock." % movimiento.id)
            continue
        for linea_mov, nueva in restar:
            linea_mov.write({"quantity": nueva})
        movimiento.write({"product_uom_qty": datos["nueva"]})
        detalle_lineas = ", ".join("%s→%s" % (l.id, miles(n)) for l, n in restar)
        print("  movimiento %-8s %s → %s   (%s)" % (
            movimiento.id, miles(datos["devuelve"] + datos["nueva"]),
            miles(datos["nueva"]), detalle_lineas))

    # Después las líneas de PDV.
    for d in detalle:
        d["linea"].write({"qty": qty_nueva})
    print("  %s líneas de PDV en %s." % (len(detalle), qty_nueva))

    # Y por último las reglas de esos productos, que es el control 0.2.
    recalcular_reglas(env, detalle)


def trabajo(env, args):
    detalle = detectar(env, args.umbral)
    if not detalle:
        print("No hay líneas por encima de %s. Nada que hacer." % miles(args.umbral))
        return
    informar_lineas(detalle)
    correcciones, huerfanas = correcciones_por_movimiento(detalle, args.qty)
    informar_movimientos(correcciones, huerfanas)
    informar_quants(env, correcciones)
    productos = env["product.product"].browse(
        sorted({d["linea"].product_id.id for d in detalle}))
    informar_reglas(env, productos, "3 bis. Reglas de esos productos ANTES")
    informar_colaterales(env, detalle)
    informar_umbral_mas_bajo(env, args.umbral)
    env.cr.execute("SELECT coalesce(max(id),0) FROM stock_valuation_layer")
    capa_tope = env.cr.fetchone()[0]
    env.cr.execute("SELECT coalesce(max(id),0) FROM account_move")
    asiento_tope = env.cr.fetchone()[0]
    if args.solo_recalculo:
        titulo("6. Aplicando (sólo recálculo)")
        print("  No se toca ninguna línea de PDV, ningún movimiento y ningún quant.")
        recalcular_reglas(env, detalle)
    else:
        aplicar(env, detalle, correcciones, args.qty)
    informar_reglas(env, productos, "7. Reglas de esos productos DESPUÉS")
    informar_generado(env, capa_tope, asiento_tope)


def main():
    parser = parser_base(__doc__)
    parser.add_argument("--umbral", type=float, default=1000000.0,
                        help="Cantidad a partir de la cual la línea se considera rota")
    parser.add_argument("--qty", type=float, default=1.0,
                        help="Cantidad con la que se corrige cada línea")
    parser.add_argument(
        "--solo-recalculo", action="store_true",
        help="Informa todo pero NO toca líneas de PDV, movimientos ni quants: sólo "
             "recalcula las reglas. Es el camino que no genera asientos contables.")
    args = parser.parse_args()
    correr(args, lambda env: trabajo(env, args))


if __name__ == "__main__":
    main()
