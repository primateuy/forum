# -*- coding: utf-8 -*-
"""Vuelve la acción de servidor «Reabastecimiento» al código estándar (ticket 3836).

El 22-12-2026 se cambió a mano en producción el código de `stock.action_replenishment`
para que abriera la lista sin regenerar el informe (contención de la caída de ese día).
Desde esta versión el que no regenera es `_get_orderpoint_action`, en Python: con el código
estándar la apertura ya es liviana, y la base queda igual que la del core —un `-u stock`
deja de ser una trampa—.

El código es el del XML de `stock` 17.0 (views/stock_orderpoint_views.xml). Sólo se escribe
si la acción no lo llama ya.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

CODIGO_ESTANDAR = """
            action = model.with_context(
                search_default_filter_to_reorder=True,
                search_default_filter_not_snoozed=True,
                default_trigger='manual',
                searchpanel_default_trigger='manual'
            ).action_open_orderpoints()
        """


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    accion = env.ref('stock.action_replenishment', raise_if_not_found=False)
    if not accion:
        return
    # Sólo las líneas de código: la contención del 22-12 nombra `action_open_orderpoints`
    # en un comentario («Código anterior: …») y no lo llama.
    lineas = [linea.strip() for linea in (accion.code or '').splitlines()]
    codigo = [linea for linea in lineas if linea and not linea.startswith('#')]
    if any('.action_open_orderpoints()' in linea for linea in codigo):
        _logger.info("Acción Reabastecimiento: ya tiene el código estándar")
        return
    accion.code = CODIGO_ESTANDAR
    _logger.info("Acción Reabastecimiento (%s): vuelta al código estándar", accion.id)
