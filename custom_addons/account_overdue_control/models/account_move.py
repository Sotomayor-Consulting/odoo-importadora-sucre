from odoo import _, api, models
from odoo.exceptions import AccessError, UserError

from ..const import SALE_INVOICING_GROUP


class AccountMove(models.Model):
    _name = 'account.move'
    _inherit = ['account.move', 'account.overdue.control.mixin']

    @api.depends(
        'partner_id', 'company_id', 'move_type', 'state', 'tax_totals',
        'invoice_line_ids.sale_line_ids', 'invoice_line_ids.display_type',
    )
    def _compute_overdue_control(self):
        return super()._compute_overdue_control()

    def _overdue_control_candidates(self):
        return self.filtered(lambda m: m.move_type == 'out_invoice' and m.state == 'draft' and m.partner_id)

    def _overdue_control_confirm(self):
        return self.action_post()

    def _overdue_control_texts(self):
        return {
            'blocked': _(
                "The following invoices cannot be posted because the customer has overdue invoices "
                "or has exceeded their credit limit:\n%(lines)s\n\n"
                "Register the pending payments, or ask a credit authorizer to bypass the block "
                "with a reason."
            ),
            'missing_reason': _(
                "A bypass reason is required to post the following invoices for customers "
                "blocked by credit control:\n%(lines)s\n\n"
                "Use the 'Bypass block' button on the invoice to enter the authorization reason."
            ),
            'done_state': 'posted',
        }

    def _get_credit_control_statuses(self):
        """Invoices of confirmed sales orders skip the overdue check: the order was the control point
        and the goods may already be delivered. The native credit limit still applies unless every
        source sales order was already approved with a credit bypass."""
        order_invoices = self.filtered(lambda m: m._is_sale_order_invoice())
        statuses = super(AccountMove, self - order_invoices)._get_credit_control_statuses()
        Partner = self.env['res.partner']
        for move, move_sudo in zip(order_invoices, order_invoices.sudo()):
            source_orders = move_sudo.invoice_line_ids.sale_line_ids.order_id
            if source_orders and all(order.overdue_bypass_reason for order in source_orders):
                statuses[move] = Partner._empty_overdue_status()
            else:
                statuses[move] = Partner._merge_credit_limit_status(None, move_sudo.partner_credit_warning)
        return statuses

    def button_draft(self):
        res = super().button_draft()
        self._reset_overdue_bypass()
        return res

    def button_cancel(self):
        res = super().button_cancel()
        self._close_unblock_requests_if_cancelled()
        return res

    def _post(self, soft=True):
        candidates = self._overdue_control_candidates()
        bypassed = candidates._check_overdue_control()
        posted = super()._post(soft=soft)
        candidates._after_overdue_control(bypassed)
        return posted

    # ------------------------------------------------------------------
    # Invoicing from sales orders (salespeople without Invoicing rights)
    # ------------------------------------------------------------------

    def _is_sale_order_invoice(self):
        """Customer invoice whose product lines all come from sales orders."""
        self.ensure_one()
        product_lines = self.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
        return bool(
            self.move_type == 'out_invoice'
            and product_lines
            and all(line.sale_line_ids for line in product_lines)
        )

    def action_post_sale_invoice(self):
        """Post draft invoices created from sales orders. Salespeople only read invoices, so posting
        runs as superuser after the checks; ``_post`` still applies the credit control."""
        if not self.env.user.has_group(SALE_INVOICING_GROUP):
            raise AccessError(_("You are not allowed to post invoices from sales orders."))
        self.check_access('read')
        for move in self:
            if move.state != 'draft' or not move._is_sale_order_invoice():
                raise UserError(_(
                    "%(invoice)s cannot be posted from Sales: only draft customer invoices whose lines "
                    "all come from sales orders can be posted. Ask the accounting team to post it.",
                    invoice=move.display_name,
                ))
        return self.sudo().action_post()

    def _sale_invoice_edi_env(self):
        """Salespeople send the SRI documents of the invoices they post as superuser: the EDI export
        reads accounting configuration (taxes, SRI payment methods, signing certificate)."""
        user = self.env.user
        if self.env.su or user.has_group('account.group_account_invoice') or not user.has_group(SALE_INVOICING_GROUP):
            return self
        self.check_access('read')
        if all(move._is_sale_order_invoice() for move in self):
            return self.sudo()
        return self  # anything else keeps the native access error

    def button_process_edi_web_services(self):
        return super(AccountMove, self._sale_invoice_edi_env()).button_process_edi_web_services()

    def action_retry_edi_documents_error(self):
        return super(AccountMove, self._sale_invoice_edi_env()).action_retry_edi_documents_error()
