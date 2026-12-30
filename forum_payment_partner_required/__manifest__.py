{
    "name": "FORUM - Proveedor o cliente obligatorio al confirmar pagos",
    "version": "17.0.1.0.0",
    "category": "Accounting",
    "author": "PrimateUY",
    "license": "LGPL-3",
    "summary": "No deja confirmar un pago sin proveedor o cliente",
    "description": """
Odoo exige el contacto al confirmar una factura, pero no al confirmar un pago:
sin contacto usa la cuenta general de deudores o acreedores y confirma sin avisar.

Este módulo frena la confirmación y dice qué falta. Guardar un borrador sin
contacto sigue permitido.

Quedan exceptuados los pagos que Odoo crea sin contacto a propósito: los del
cierre de caja del punto de venta, los gastos de empleados pagados por la empresa
y las transferencias internas. Además, cada diario de banco o efectivo tiene el
interruptor «Permitir pagos sin proveedor o cliente», apagado de fábrica.
    """,
    # l10n_uy_einvoice_base no aporta campos: se depende de él para que este
    # control corra ANTES de que su `_post` tome el número del pago.
    "depends": ["point_of_sale", "hr_expense", "l10n_uy_einvoice_base"],
    "data": [
        "views/account_journal_views.xml",
    ],
    "installable": True,
    "application": False,
}
