#!/usr/bin/env python3
"""
0.9 — Reparte los grupos «Reposición — sucursal» y «Reposición — central».

En Forum reponen Eduardo o Mathías. La sucursal mira sus reglas y ajusta mínimo y máximo,
pero no ordena: hoy cualquiera de los 44 usuarios de sucursal puede disparar transferencias
desde el centro logístico, y 34.765 reglas las escribió por última vez uno de ellos.

Los grupos los crea el módulo (`forum_reorder_origin`, 17.0.2.9.0). Este script sólo decide
QUIÉN va en cada uno, que es lo que cambia de base en base y por eso no va en un data file.

  central   : los logins de --central (por defecto Eduardo, Mathías y Luis).
  sucursal  : los usuarios del grupo «Usuarios Sucursales» que no sean central.

No saca a nadie de ningún grupo que ya tenga, salvo --quitar-masiva, que le saca
«Reposición masiva» a quien no sea central (quedó asignado a mano en su momento).

Uso
---
    python3 asignar_grupos_reposicion.py --db o17_forum --config ../../../forum.conf
    python3 asignar_grupos_reposicion.py --db o17_forum --config ../../../forum.conf --aplicar
"""

import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from _comun import correr, parser_base, tabla, titulo  # noqa: E402

CENTRAL_POR_DEFECTO = [
    "eduardouru@gmail.com",   # EDUARDO F. PEREIRA HERNANDEZ
    "morono@forum.com.uy",    # MATHIAS GABRIEL OROÑO GELPI
    "ltorres@primate.uy",     # Luis Torres
]
GRUPO_SUCURSALES = "Grupo de Seguridad - Usuarios Sucursales"


def _grupo(env, xmlid):
    grupo = env.ref(xmlid, raise_if_not_found=False)
    if not grupo:
        raise SystemExit(
            "No existe %s. Hay que actualizar forum_reorder_origin a 17.0.2.9.0 primero." % xmlid)
    return grupo


def trabajo(env, args):
    central = _grupo(env, "forum_reorder_origin.group_reposicion_central")
    sucursal = _grupo(env, "forum_reorder_origin.group_reposicion_sucursal")
    masiva = _grupo(env, "forum_reorder_origin.group_reposicion_masiva")

    titulo("0. Estado de los grupos antes")
    tabla(["grupo", "usuarios"],
          [[g.name, len(g.users)] for g in (central, sucursal, masiva)])

    usuarios_central = env["res.users"].search([("login", "in", args.central)])
    faltantes = set(args.central) - set(usuarios_central.mapped("login"))
    if faltantes:
        print("\n  ⚠ Logins que no existen en esta base: %s" % ", ".join(sorted(faltantes)))

    grupo_sucursales = env["res.groups"].search(
        [("name", "=", GRUPO_SUCURSALES)], limit=1)
    if not grupo_sucursales:
        print("\n  ⚠ No existe el grupo «%s»: no hay a quién poner en sucursal."
              % GRUPO_SUCURSALES)
        usuarios_sucursal = env["res.users"]
    else:
        usuarios_sucursal = grupo_sucursales.users - usuarios_central

    titulo("1. A «Reposición — central»")
    tabla(["id", "login", "nombre", "ya lo tenía"],
          [[u.id, u.login, u.name, u in central.users] for u in usuarios_central])

    titulo("2. A «Reposición — sucursal» (grupo «%s», sin los de central)" % GRUPO_SUCURSALES)
    tabla(["id", "login", "nombre", "ya lo tenía"],
          [[u.id, u.login, u.name, u in sucursal.users]
           for u in usuarios_sucursal.sorted("login")])
    print("\n  Total: %s a central, %s a sucursal."
          % (len(usuarios_central), len(usuarios_sucursal)))

    sobrante_masiva = masiva.users - usuarios_central
    titulo("3. Quién tiene «Reposición masiva» y no va a ser central")
    tabla(["id", "login", "nombre"],
          [[u.id, u.login, u.name] for u in sobrante_masiva.sorted("login")])
    if sobrante_masiva and not args.quitar_masiva:
        print("\n  Se dejan como están. Para sacárselo: --quitar-masiva.")

    if usuarios_central:
        central.sudo().write({"users": [(4, u.id) for u in usuarios_central]})
    if usuarios_sucursal:
        sucursal.sudo().write({"users": [(4, u.id) for u in usuarios_sucursal]})
    if args.quitar_masiva and sobrante_masiva:
        masiva.sudo().write({"users": [(3, u.id) for u in sobrante_masiva]})
    env.flush_all()

    titulo("4. Estado de los grupos después")
    for grupo in (central, sucursal, masiva):
        grupo.invalidate_recordset(["users"])
    tabla(["grupo", "usuarios"],
          [[g.name, len(g.users)] for g in (central, sucursal, masiva)])

    titulo("5. Control: quién ve el botón «Ordenar»")
    ve = env["res.users"].search_count(
        [("groups_id", "in", central.ids), ("active", "=", True)])
    no_ve = env["res.users"].search_count(
        [("groups_id", "in", sucursal.ids), ("groups_id", "not in", central.ids),
         ("active", "=", True)])
    print("  Usuarios activos que lo ven (central): %s" % ve)
    print("  Usuarios activos que NO lo ven (sólo sucursal): %s" % no_ve)


def main():
    parser = parser_base(__doc__)
    parser.add_argument("--central", action="append", default=None,
                        help="Login que va a «Reposición — central» (se puede repetir)")
    parser.add_argument("--quitar-masiva", action="store_true",
                        help="Saca «Reposición masiva» a quien no sea central")
    args = parser.parse_args()
    if not args.central:
        args.central = CENTRAL_POR_DEFECTO
    correr(args, lambda env: trabajo(env, args))


if __name__ == "__main__":
    main()
