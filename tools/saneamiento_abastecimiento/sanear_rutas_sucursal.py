#!/usr/bin/env python3
"""
0.3 — Reglas sin ninguna ruta de abastecimiento que llegue.

Qué arregla
-----------
Al ordenar, esas reglas fallan con «No se encontró regla para abastecer». Las dos últimas
corridas de reposición de la base (REP/00047 y REP/00048, 13/11) fallaron enteras por esto:
2.012 de 2.012 reglas. De las 30.731 sin ruta, 25.631 son de AVENTURA SHOPPING.

La ruta existe en los 40 almacenes; lo que falta es que el PRODUCTO la tenga. El script usa
la acción que ya trae el módulo, `action_agregar_ruta_sucursal`, que sólo AGREGA rutas:
nunca saca ninguna, así que no puede dejar sin ruta a otra regla.

Lo que conviene saber antes de aplicarlo
----------------------------------------
Escribir `route_ids` en una plantilla dispara las 6 automatizaciones «Auto Selección de
Rutas» (`base.automation` sobre product.template, `on_create_or_write`, sin campos
disparadores). Cada una agrega las 40 rutas de sucursal —con operación `add`, nunca quitan—
a las plantillas de su cluster. O sea: a las plantillas CON cluster no les queda sólo la ruta
de la sucursal de la regla, les quedan las 40.

Eso es lo que el proceso de cluster haría igual la próxima vez que alguien guarde el
producto; acá pasa de golpe. El informe lo mide por separado para que se vea.

Por qué faltaba la ruta de AVENTURA: la ruta 323 SÍ está en las 6 automatizaciones. Lo que
nunca pasó es que esas 831 plantillas se volvieran a guardar después de que se agregara. El
disparo es por escritura, no por alta de sucursal.

Uso
---
    python3 sanear_rutas_sucursal.py --db o17_forum --config ../../../forum.conf
    python3 sanear_rutas_sucursal.py --db o17_forum --config ../../../forum.conf --aplicar

Opciones propias:
    --almacen CODIGO   corrige sólo ese almacén (se puede repetir). Sin esto, todos.
    --limite N         corta en N reglas, para probar el camino completo sin tocar 30 mil.
"""

import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from _comun import correr, miles, parser_base, tabla, titulo  # noqa: E402


def sin_ruta(env, codigos=None):
    """Recordset de reglas activas sin ninguna regla de abastecimiento que llegue."""
    Regla = env["stock.warehouse.orderpoint"]
    ids = Regla._ids_sin_ruta()
    reglas = Regla.browse(sorted(ids))
    if codigos:
        reglas = reglas.filtered(lambda r: r.warehouse_id.code in codigos)
    return reglas


def informar_por_almacen(reglas, encabezado):
    titulo(encabezado)
    por_almacen = {}
    for regla in reglas:
        clave = (regla.warehouse_id.code or "?", regla.warehouse_id.name)
        datos = por_almacen.setdefault(clave, {"reglas": 0, "plantillas": set()})
        datos["reglas"] += 1
        datos["plantillas"].add(regla.product_id.product_tmpl_id.id)
    filas = [[codigo, nombre, datos["reglas"], len(datos["plantillas"])]
             for (codigo, nombre), datos in
             sorted(por_almacen.items(), key=lambda x: -x[1]["reglas"])]
    tabla(["código", "almacén", "reglas sin ruta", "plantillas"], filas)
    print("\n  Total: %s reglas en %s almacenes, %s plantillas distintas." % (
        len(reglas), len(por_almacen),
        len({r.product_id.product_tmpl_id.id for r in reglas})))
    return por_almacen


def informar_clusters(env, reglas):
    titulo("2. Qué va a hacer la automatización de rutas")
    plantillas = env["product.template"].browse(
        sorted({r.product_id.product_tmpl_id.id for r in reglas}))
    con_cluster = plantillas.filtered(lambda p: p.warehouse_group_id)
    sin_cluster = plantillas - con_cluster
    print("  Plantillas a tocar: %s" % len(plantillas))
    print("    con cluster: %s  → la automatización les agrega las 40 rutas de sucursal"
          % len(con_cluster))
    print("    sin cluster: %s  → sólo reciben la ruta que escribe la acción"
          % len(sin_cluster))
    if sin_cluster:
        filas = [[p.id, (p.default_code or ""), p.name[:46]] for p in sin_cluster[:20]]
        tabla(["plantilla", "código", "nombre"], filas)
        print("\n  Esas plantillas sin cluster son también parte del punto 0.4.")
    por_cluster = {}
    for plantilla in con_cluster:
        grupo = plantilla.warehouse_group_id.name
        por_cluster[grupo] = por_cluster.get(grupo, 0) + 1
    tabla(["cluster", "plantillas"],
          sorted(por_cluster.items(), key=lambda x: -x[1]))


def rutas_antes(env, plantillas):
    return {p.id: set(p.route_ids.ids) for p in plantillas}


def informar_rutas_agregadas(env, plantillas, antes):
    titulo("5. Rutas agregadas, por plantilla")
    por_cantidad = {}
    total = 0
    for plantilla in plantillas:
        nuevas = set(plantilla.route_ids.ids) - antes.get(plantilla.id, set())
        total += len(nuevas)
        por_cantidad[len(nuevas)] = por_cantidad.get(len(nuevas), 0) + 1
    tabla(["rutas nuevas en la plantilla", "plantillas"],
          sorted(por_cantidad.items()))
    print("\n  Enlaces producto-ruta nuevos en total: %s" % miles(total))
    print("  Un salto de 1 es la acción sola; de ~40, la automatización del cluster.")


def trabajo(env, args):
    codigos = set(args.almacen or [])
    arranque = time.time()
    reglas = sin_ruta(env, codigos)
    print("Detección de reglas sin ruta: %.1f s" % (time.time() - arranque))
    if not reglas:
        print("No hay reglas sin ruta. Nada que hacer.")
        return
    if args.limite:
        reglas = reglas[:args.limite]
        print("\n⚠ Limitado a %s reglas por --limite." % args.limite)

    informar_por_almacen(reglas, "1. Reglas sin ruta de abastecimiento, ANTES")
    informar_clusters(env, reglas)

    titulo("3. Ruta duplicada archivada")
    duplicadas = env["stock.route"].with_context(active_test=False).search(
        [("supplied_wh_id", "!=", False), ("active", "=", False)])
    if duplicadas:
        tabla(["ruta", "nombre", "almacén que abastece", "activa"],
              [[r.id, r.name[:54], r.supplied_wh_id.code or r.supplied_wh_id.name, r.active]
               for r in duplicadas])
        print("\n  Ya están archivadas: no hay nada que archivar y ninguna automatización")
        print("  las agrega. Se listan para dejar constancia.")
    else:
        print("  No hay rutas de sucursal archivadas.")

    plantillas = env["product.template"].browse(
        sorted({r.product_id.product_tmpl_id.id for r in reglas}))
    antes = rutas_antes(env, plantillas)

    titulo("4. Aplicando la acción del módulo")
    arranque = time.time()
    resultado = reglas.action_agregar_ruta_sucursal()
    env.flush_all()
    print("  %s" % (resultado.get("params", {}).get("message", "")).replace("\n", "\n  "))
    print("  Tardó %.1f s." % (time.time() - arranque))

    plantillas.invalidate_recordset(["route_ids"])
    informar_rutas_agregadas(env, plantillas, antes)

    arranque = time.time()
    quedan = sin_ruta(env, codigos)
    titulo("6. Reglas sin ruta, DESPUÉS (%.1f s de recálculo)" % (time.time() - arranque))
    if not quedan:
        print("  Ninguna. Las %s quedaron con ruta." % len(reglas))
        return
    informar_por_almacen(quedan, "6 bis. Lo que queda sin ruta y por qué")
    sin_ruta_de_sucursal = quedan.filtered(
        lambda r: not env["stock.route"].search_count(
            [("supplied_wh_id", "=", r.warehouse_id.id), ("product_selectable", "=", True)]))
    print("\n  De ésas, %s son de un almacén que NO tiene ruta de abastecimiento propia:"
          % len(sin_ruta_de_sucursal))
    print("  %s" % ", ".join(sorted(set(
        sin_ruta_de_sucursal.mapped("warehouse_id.name")))) or "  (ninguna)")


def main():
    parser = parser_base(__doc__)
    parser.add_argument("--almacen", action="append",
                        help="Código de almacén a corregir (se puede repetir)")
    parser.add_argument("--limite", type=int, default=0,
                        help="Corta en N reglas (0 = todas)")
    args = parser.parse_args()
    correr(args, lambda env: trabajo(env, args))


if __name__ == "__main__":
    main()
