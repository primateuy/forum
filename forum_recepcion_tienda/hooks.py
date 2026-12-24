import logging

_logger = logging.getLogger(__name__)

NOMBRE_TIPO_RECEPCION = 'Recepcion desde Deposito Central'


def post_init_hook(env):
    """Marca los tipos «Recepcion desde Deposito Central» para la confirmación automática.

    Se buscan por el nombre en español, que es como están en Forum (42 tipos en producción,
    uno por tienda). Los que emiten CFE o están integrados con WIS no se marcan: la
    confirmación automática no debe disparar ni e-Remitos ni WIS.
    """
    tipos = env['stock.picking.type'].with_context(lang='es_UY', active_test=False).search([
        ('code', '=', 'incoming'),
        ('name', '=', NOMBRE_TIPO_RECEPCION),
    ])
    tipos = tipos.filtered(lambda t: not t._forum_tipo_excluido())
    tipos.write({'forum_autoconfirmar_recepcion': True})
    _logger.info('Confirmación automática de recepciones: %s tipos marcados', len(tipos))
