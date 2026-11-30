{
    "name": "FORUM - Formato obligatorio del numero de asiento",
    "version": "17.0.1.0.0",
    "category": "Accounting",
    "author": "PrimateUY",
    "license": "LGPL-3",
    "summary": "Impide que un asiento mal numerado secuestre la numeracion de un diario",
    "description": """
En Odoo 17 los asientos contables NO usan ``ir.sequence``: el numero sale del
``sequence.mixin``, que lo deduce del **ultimo asiento del mismo diario**. Por
eso, si alguien crea un asiento manual y escribe cualquier cosa en el campo
*Numero* (un cupon, un CFE, una referencia), todos los asientos que vengan
despues en ese diario heredan ese texto como numeracion.

En el diario de Punto de Venta de FORUM eso paso 10 veces entre octubre y
noviembre de 2026, y dejo los asientos de cierre de sesion numerados como
``AJUSTE POR REDONDEO4414`` y ``B-3719922-214765780014 (B 3719922)``.

Este modulo agrega al diario un formato obligatorio (expresion regular) y una
fecha a partir de la cual exigirlo. Los asientos anteriores a esa fecha no se
tocan, asi que se puede activar sobre un diario con historia sucia sin romper
nada.

No reemplaza la numeracion de Odoo: la protege. El numero lo sigue asignando el
``sequence.mixin`` como siempre.

A diferencia de ``sequence_override_regex`` (el campo tecnico del core), esta
validacion ignora los asientos en borrador sin numerar y los anteriores a la
fecha de corte, que es lo que hace que ``sequence_override_regex`` sea
inaplicable sobre un diario que ya tiene asientos con formatos distintos.
    """,
    "depends": ["account"],
    "data": [
        "views/account_journal_views.xml",
    ],
    "installable": True,
    "application": False,
}
