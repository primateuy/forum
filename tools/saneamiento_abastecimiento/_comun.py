# -*- coding: utf-8 -*-
"""Arranque compartido de los scripts de saneamiento.

Todos corren en modo librería contra una base local: abren el registro de Odoo, trabajan
dentro de UNA transacción y, salvo que se pase --aplicar, hacen ROLLBACK al final. El modo
por defecto es el ensayo: hay que pedir explícitamente que se guarde.
"""

import argparse
import os
import sys


def parser_base(descripcion):
    parser = argparse.ArgumentParser(
        description=descripcion,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="Nombre de la base de datos")
    parser.add_argument(
        "--config", required=True,
        help="Ruta al .conf del servidor (hace falta por su addons_path)")
    parser.add_argument(
        "--odoo-bin",
        default=os.path.expanduser("~/Desktop/Odoo/shared/odoo/community"),
        help="Carpeta del código de Odoo (la que contiene odoo-bin)")
    parser.add_argument(
        "--aplicar", action="store_true",
        help="Guarda los cambios. Sin esta opción es un ensayo y se revierte todo.")
    return parser


def abrir(args):
    """Devuelve (odoo, Environment) con la configuración ya parseada."""
    sys.path.insert(0, args.odoo_bin)
    import odoo  # noqa: E402
    from odoo.api import Environment  # noqa: E402

    odoo.tools.config.parse_config(["-c", args.config, "-d", args.db])
    return odoo, Environment


def correr(args, trabajo):
    """Abre el cursor, corre `trabajo(env)` y commitea o revierte según --aplicar."""
    odoo, Environment = abrir(args)
    registro = odoo.registry(args.db)
    with registro.cursor() as cr:
        env = Environment(cr, odoo.SUPERUSER_ID, {})
        modo = "APLICANDO" if args.aplicar else "ENSAYO (no se guarda nada)"
        print("\n" + "=" * 78)
        print("Base: %s   Modo: %s" % (args.db, modo))
        print("=" * 78 + "\n")
        trabajo(env)
        if args.aplicar:
            cr.commit()
            print("\n>>> Cambios GUARDADOS.\n")
        else:
            cr.rollback()
            print("\n>>> ENSAYO: no se guardó nada. Volvé a correrlo con --aplicar.\n")


def titulo(texto):
    print("\n" + texto)
    print("-" * len(texto))


def tabla(encabezados, filas):
    """Imprime una tabla de texto alineada."""
    if not filas:
        print("  (sin filas)")
        return
    columnas = list(zip(*([encabezados] + [[str(c) for c in f] for f in filas])))
    anchos = [max(len(str(c)) for c in col) for col in columnas]
    linea = "  " + "  ".join(str(h).ljust(a) for h, a in zip(encabezados, anchos))
    print(linea)
    print("  " + "  ".join("-" * a for a in anchos))
    for fila in filas:
        print("  " + "  ".join(str(c).ljust(a) for c, a in zip(fila, anchos)))


def miles(valor):
    """Número con separador de miles, para que 9065002026000 se pueda leer."""
    if isinstance(valor, float) and valor == int(valor):
        valor = int(valor)
    if isinstance(valor, int):
        return "{:,}".format(valor).replace(",", ".")
    return "{:,.2f}".format(valor).replace(",", "\x00").replace(".", ",").replace("\x00", ".")
