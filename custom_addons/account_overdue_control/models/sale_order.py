from odoo import _, api, models
from odoo.exceptions import AccessError


class SaleOrder(models.Model):
    _name = 'sale.order'
    _inherit = ['sale.order', 'account.overdue.control.mixin']

    @api.depends('partner_id', 'company_id', 'state', 'amount_total')
    def _compute_overdue_control(self):
        return super()._compute_overdue_control()

    def _overdue_control_candidates(self):
        return self.filtered(lambda o: o.state in ('draft', 'sent') and o.partner_id)

    def _overdue_control_confirm(self):
        return self.action_confirm()

    def _overdue_control_texts(self):
        return {
            'blocked': _(
                "The following sales orders cannot be confirmed and must remain as quotations "
                "because the customer has overdue invoices or has exceeded their credit limit:\n"
                "%(lines)s\n\n"
                "Register the pending payments, or ask a credit authorizer to bypass the block "
                "with a reason."
            ),
            'missing_reason': _(
                "A bypass reason is required to confirm the following sales orders for customers "
                "blocked by credit control:\n%(lines)s\n\n"
                "Use the 'Bypass block' button on the quotation to enter the authorization reason."
            ),
            'done_state': 'sale',
        }

    def _check_payment_term_access(self, order_vals):
        """Non-authorizers may only keep the customer's own payment terms (the field is editable natively)."""
        if self.env.su or self.env['res.partner']._can_manage_credit_limit():
            return
        for order, vals in order_vals:
            partner = self.env['res.partner'].browse(vals['partner_id']) if vals.get('partner_id') else order.partner_id
            company = self.env['res.company'].browse(vals.get('company_id')) or order.company_id or self.env.company
            expected = partner.sudo().with_company(company).commercial_partner_id.property_payment_term_id
            if (vals['payment_term_id'] or False) != expected.id:
                raise AccessError(_("Only credit authorizers can modify customer credit limits and payment terms."))

    @api.model_create_multi
    def create(self, vals_list):
        self._check_payment_term_access([(self.browse(), vals) for vals in vals_list if 'payment_term_id' in vals])
        return super().create(vals_list)

    def write(self, vals):
        if 'payment_term_id' in vals:
            self._check_payment_term_access([(order, vals) for order in self])
        return super().write(vals)

    def action_draft(self):
        res = super().action_draft()
        self._reset_overdue_bypass()
        return res

    def _action_cancel(self):
        res = super()._action_cancel()
        self._close_unblock_requests_if_cancelled()
        return res

    def action_confirm(self):
        candidates = self._overdue_control_candidates()
        bypassed = candidates._check_overdue_control()
        res = super().action_confirm()
        candidates._after_overdue_control(bypassed)
        return res
