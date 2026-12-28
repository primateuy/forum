-- 3859: entregas y recepciones de franquicia sin validar, por tienda. Sólo lectura.
-- situacion = 'entra': lo que toma regularizar_entregas_franquicia.py (y el cron). De esas filas
-- salen los conteos esperados. Las demás filas quedan afuera y dicen por qué.
WITH tiendas AS (
  SELECT DISTINCT t.warehouse_id AS id
  FROM pos_config pc
  JOIN sale_order_type t ON t.id = pc.tipo_pedido_venta_id
  WHERE pc.crear_order_venta
), pendientes AS (
  SELECT sp.id, sp.state, pt.code, w.name AS tienda, w.id AS tienda_id, sp.sale_id, ls.usage AS desde, so.date_order,
         coalesce(sp.sale_id IN (SELECT po.sale_order_id FROM pos_order po WHERE po.sale_order_id IS NOT NULL), false)
           AS con_ticket
  FROM stock_picking sp
  JOIN stock_picking_type pt ON pt.id = sp.picking_type_id AND pt.code IN ('incoming', 'outgoing')
  JOIN stock_warehouse w ON w.id = pt.warehouse_id
  JOIN stock_location ls ON ls.id = sp.location_id
  LEFT JOIN sale_order so ON so.id = sp.sale_id
  WHERE sp.state IN ('draft', 'waiting', 'confirmed', 'assigned')
), clasificadas AS (
  SELECT p.id, p.code, p.tienda, p.tienda_id, p.date_order,
         CASE
           WHEN p.code = 'incoming' AND p.desde <> 'customer' THEN 'afuera: no viene del cliente (depósito o proveedor)'
           WHEN p.sale_id IS NULL THEN 'afuera: sin pedido de venta'
           WHEN NOT p.con_ticket THEN 'afuera: el pedido no tiene ticket del PDV vinculado'
           WHEN p.state IN ('draft', 'waiting') THEN 'afuera: en borrador o en espera de otra operación'
           ELSE 'entra'
         END AS situacion
  FROM pendientes p
  WHERE p.con_ticket OR p.tienda_id IN (SELECT id FROM tiendas)
)
SELECT c.tienda, c.tienda_id,
       CASE c.code WHEN 'outgoing' THEN 'entrega' ELSE 'recepcion' END AS clase,
       c.situacion,
       count(DISTINCT c.id) AS operaciones,
       coalesce(sum(sm.product_uom_qty), 0) AS unidades,
       count(DISTINCT c.id) FILTER (WHERE c.date_order::time < '03:00:00') AS de_noche,
       min(timezone('America/Montevideo', timezone('UTC', c.date_order)))::date AS primera_venta,
       max(timezone('America/Montevideo', timezone('UTC', c.date_order)))::date AS ultima_venta
FROM clasificadas c
LEFT JOIN stock_move sm ON sm.picking_id = c.id AND sm.state NOT IN ('done', 'cancel')
GROUP BY 1, 2, 3, 4
ORDER BY 4 DESC, 1, 3
