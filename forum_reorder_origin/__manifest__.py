{
    'name': 'FORUM - Optimización Reglas de Abastecimiento',
    'version': '17.0.3.0.0',
    'category': 'Inventory/Inventory',
    'summary': 'Agrega información de origen, sincroniza múltiplos y valida stock en reglas de reabastecimiento',
    'description': """
        - Columnas de stock en origen (a la mano, disponible, pronosticado) en reglas de reabastecimiento
        - Sincronización del múltiplo de distribución desde el producto a las reglas
        - Validación de stock disponible en origen al ejecutar reabastecimiento
        - Filtros de reglas cumplibles / no cumplibles
        - La validación agrupa por (producto, almacén origen): las reglas que compiten por el
          mismo stock se evalúan en conjunto, no una por una
        - Columna de faltante en origen, totalizable en la lista
        - Wizard para repartir el stock insuficiente entre las reglas del mismo origen,
          reusando el motor de distribución de primate_reposicion_avanzada
        - El criterio de reparto se puede cambiar cuantas veces haga falta hasta ordenar:
          se guarda la demanda original y cada reparto se recalcula desde ahí
        - Acción para restaurar la demanda original y deshacer un reparto
        - Stock insuficiente en origen: en vez de cortar el reabastecimiento, se ofrece el
          criterio de distribución, se ordena lo que entra —completo o incompleto, siempre
          respetando el múltiplo— y se cierra con un resumen navegable de lo cumplido y lo
          pendiente
        - Reposición en segundo plano: con muchas reglas, «Ordenar» crea un proceso (REP/…)
          que corre por tandas encadenadas por HTTP, sin cron, con avance en vivo; las reglas
          sin stock en origen se saltean y se listan
        - Pantalla «Faltantes en Origen»: un renglón por producto y almacén origen, con lo
          que piden todas sus reglas juntas, lo disponible y lo que falta; desde ahí se ven
          las N reglas del conflicto o se reparte el stock
        - El faltante se separa en dos motivos: origen en cero (no hay nada que repartir) y
          stock parcial (lo resuelve el criterio de distribución)
        - La demanda se calcula sobre stock >= 0: un pronóstico negativo no se suma al pedido
        - Tope de cantidad: el mínimo y el máximo no pueden superarlo, y una cantidad a pedir
          por encima del tope se marca como demanda sospechosa, con su filtro
        - Grupos «Reposición — sucursal» y «Reposición — central»: ordenar, automatizar y
          distribuir son de logística central
    """,
    'author': 'Primate',
    'website': 'https://primateuy.odoo.com',
    # primate_reposicion_avanzada se usa solo por el mixin de distribución
    # (primate.distribution.strategy.mixin): no hay acoplamiento con el resto del módulo.
    'depends': ['stock', 'product', 'automatic_crossdocking', 'primate_reposicion_avanzada', 'reorden_rendimiento', 'setu_advance_reordering'],
    'data': [
        'security/reposicion_proceso_security.xml',
        'security/ir.model.access.csv',
        'data/reposicion_proceso_data.xml',
        'data/regeneracion_informe_data.xml',
        'wizard/reorder_warning_wizard_views.xml',
        'wizard/reorder_distribution_wizard_views.xml',
        'wizard/reorder_result_wizard_views.xml',
        'views/stock_orderpoint_views.xml',
        'views/reorder_shortfall_group_views.xml',
        'views/product_template_views.xml',
        'views/reposicion_proceso_views.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'forum_reorder_origin/static/src/reposicion_progreso/reposicion_progreso.js',
            'forum_reorder_origin/static/src/reposicion_progreso/reposicion_progreso.xml',
            'forum_reorder_origin/static/src/orderpoint_list/orderpoint_list_controller.js',
            'forum_reorder_origin/static/src/orderpoint_list/orderpoint_list_buttons.xml',
        ],
    },
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}
