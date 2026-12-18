# Control de crédito (account_overdue_control)

Bloquea la **confirmación de órdenes de venta** y la **publicación de facturas de cliente**
cuando el cliente tiene cartera vencida o supera su cupo de crédito. La orden de venta es el
punto de control: si no se confirma, no se crea la entrega.

## Reglas

- **Vencidas**: partidas por cobrar abiertas con vencimiento anterior a hoy menos los días de
  gracia, por encima de la tolerancia (`res.partner._get_overdue_control_status_batch`).
- **Cupo**: aviso nativo `partner_credit_warning` de Odoo (deuda + órdenes por facturar +
  documento mayor que `credit_limit`). Cupo 0 = sin límite; sin cupo propio se usa el
  predeterminado de la compañía.
- **Facturas de órdenes**: si todas sus líneas vienen de órdenes, no se controlan vencidas
  porque ya se controló la orden (`account.move._get_credit_control_statuses`). El cupo se sigue
  controlando, salvo que todas las órdenes origen ya hayan sido liberadas con bypass de un
  autorizador.
- **Exentos**: clientes marcados por compañía, con motivo obligatorio, no se controlan por
  vencidas (`res.partner.overdue_control_exempt`).

Un **Autorizador de crédito** libera el bloqueo con un motivo obligatorio (asistente "Omitir
bloqueo"); queda registrado en el documento y en el chatter.

## Roles (grupos)

- **Autorizador de crédito**: edita cupo, términos de pago y exenciones; omite bloqueos.
- **Facturar desde órdenes de venta** (Ventas): publica solo facturas creadas desde órdenes,
  sin el grupo Facturación. Incluye Cobranza.
- **Cobranza (solo lectura)** (Contabilidad): facturas, pagos e informes de clientes, sin
  facturas de proveedor ni estados financieros.

Los XML-ID de grupos y del tipo de actividad están en `const.py`.

## Solicitudes al autorizador

Asistente `account.credit.request.wizard`: "Solicitar condiciones de crédito" (engranaje del
contacto) y "Solicitar desbloqueo" (aviso de la orden/factura). Crea una actividad del tipo
**Solicitud de crédito**; una sola pendiente por documento. Se cierran solas:

- la de condiciones, cuando un autorizador cambia el cupo o los términos de pago del cliente;
- la de desbloqueo, al confirmar/publicar el documento o al cancelarlo.

## Configuración (Ajustes > Contabilidad)

- Activar **Límite de crédito de los clientes** y fijar el cupo predeterminado (250).
- Bloque **Control de facturas vencidas**: días de gracia, tolerancia (recomendado > 0 para no
  bloquear por centavos), incluir asientos por cobrar importados, fecha de corte.
- Los pagos solo reducen la deuda si generan asiento: el método de pago del diario necesita
  **cuenta de pagos pendientes** (p. ej. Caja Chica).

## Extender a otro documento

Heredar `account.overdue.control.mixin` e implementar `_overdue_control_candidates` (documentos
aún controlables), `_overdue_control_confirm` (confirmar/publicar) y `_overdue_control_texts`
(mensajes y estado final); llamar `_check_overdue_control` antes de confirmar y
`_after_overdue_control` después, como en `sale_order.py`.

## Tests

```bash
odoo-bin -d <db> -i account_overdue_control --test-tags /account_overdue_control --stop-after-init
```
