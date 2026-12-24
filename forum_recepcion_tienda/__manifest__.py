{
    'name': 'FORUM - Confirmación automática de recepciones en tiendas',
    'version': '17.0.1.0.1',
    'category': 'Inventory/Inventory',
    'summary': 'Confirma sola la recepción en tienda a los 10 días del envío del depósito',
    'description': """
        Ticket 3874. Las recepciones «Recepcion desde Deposito Central» que la tienda no
        confirmó quedan en Listo con la mercadería en Tránsito, y la tienda vende en negativo.

        - Una tarea nocturna confirma las recepciones cuyo último envío del depósito tiene 10
          días o más: pasa a Existencias de la tienda lo que está en Tránsito.
        - Lo que no llegó se cancela si el envío del depósito ya está cerrado o si no tiene
          envío; si sigue abierto queda pendiente en una recepción nueva, para cuando el
          depósito lo despache.
        - Sin correos, SMS, e-Remitos ni envíos a WIS. Deja una nota en cada recepción.
        - La misma lógica sirve para la regularización, por tienda, con
          scripts/regularizar_recepciones.py.
        - La tarea queda apagada al instalar.
    """,
    'author': 'Primate',
    'website': 'https://primateuy.odoo.com',
    'depends': ['stock'],
    'data': [
        'data/ir_config_parameter.xml',
        'data/ir_cron.xml',
        'views/stock_picking_type_views.xml',
    ],
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}
