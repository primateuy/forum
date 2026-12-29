-- 3859: asientos de entregas de franquicia con la fecha corrida, uno por fila. Sólo lectura.
-- Causa: la entrega de una venta nocturna (de 21:00 a 24:00 en Uruguay) se validó después de la
-- venta y tomó la fecha del pedido en UTC, que es el día siguiente.
-- corrida: 'dia' = mismo mes; 'mes' = cambia de mes; 'anio' = cambia de año (no se toca).
-- posible_manual: se validó el mismo día que quedó en el asiento, así que pudo ser a mano.
WITH ventas AS (
  SELECT so.id, so.name, so.date_order, so.date_order::date AS dia_utc,
         timezone('America/Montevideo', timezone('UTC', so.date_order))::date AS dia_uy
  FROM sale_order so
  WHERE so.date_order::time < '03:00:00'
    AND so.id IN (SELECT po.sale_order_id FROM pos_order po WHERE po.sale_order_id IS NOT NULL)
), corridos AS (
  SELECT DISTINCT am.id AS asiento_id, am.name AS asiento, am.state AS estado, am.company_id AS empresa_id,
         am.journal_id AS diario_id, am.date AS fecha_actual, v.dia_uy AS fecha_correcta,
         am.amount_total AS importe, am.inalterable_hash IS NOT NULL AS con_hash,
         sp.id AS operacion_id, sp.name AS operacion, v.name AS venta, w.id AS tienda_id, w.name AS tienda,
         timezone('America/Montevideo', timezone('UTC', sp.date_done))::date = am.date AS posible_manual
  FROM ventas v
  JOIN stock_picking sp ON sp.sale_id = v.id AND sp.state = 'done' AND sp.date_done > v.date_order + interval '10 minutes'
  JOIN stock_picking_type pt ON pt.id = sp.picking_type_id AND pt.code = 'outgoing'
  JOIN stock_warehouse w ON w.id = pt.warehouse_id
  JOIN stock_move sm ON sm.picking_id = sp.id
  JOIN stock_valuation_layer svl ON svl.stock_move_id = sm.id AND svl.stock_valuation_layer_id IS NULL
  JOIN account_move am ON am.id = svl.account_move_id AND am.date = v.dia_utc AND am.state = 'posted'
  WHERE v.dia_utc <> v.dia_uy
)
SELECT c.asiento_id, c.asiento, c.estado, c.empresa_id, c.diario_id, c.fecha_actual, c.fecha_correcta, c.importe,
       c.con_hash, c.operacion_id, c.operacion, c.venta, c.tienda_id, c.tienda, c.posible_manual,
       CASE
         WHEN date_trunc('month', c.fecha_actual) = date_trunc('month', c.fecha_correcta) THEN 'dia'
         WHEN date_trunc('year', c.fecha_actual) = date_trunc('year', c.fecha_correcta) THEN 'mes'
         ELSE 'anio'
       END AS corrida,
       EXISTS (SELECT 1 FROM account_move_line l WHERE l.move_id = c.asiento_id AND l.matching_number IS NOT NULL) AS conciliado
FROM corridos c
ORDER BY c.fecha_correcta, c.asiento_id
