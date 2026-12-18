from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..const import AUTHORIZER_GROUP, COLLECTION_GROUPS

BYPASS_FIELDS = {'overdue_bypass_reason', 'overdue_bypass_user_id', 'overdue_bypass_date'}


class AccountOverdueControlMixin(models.AbstractModel):
    """Credit control shared by sales orders and customer invoices.

    Overdue receivables and the native credit limit block the document; a credit authorizer
    releases it with a mandatory reason, which is stored and logged in the chatter.
    """
    _name = 'account.overdue.control.mixin'
    _description = 'Credit Control Mixin'

    overdue_control_blocked = fields.Boolean(compute='_compute_overdue_control', string='Blocked by Overdue Invoices')
    overdue_control_message = fields.Char(compute='_compute_overdue_control', string='Overdue Control Message')
    overdue_control_can_view_invoices = fields.Boolean(compute='_compute_overdue_control')
    can_edit_payment_term = fields.Boolean(compute='_compute_can_edit_payment_term')
    overdue_bypass_reason = fields.Text(string='Overdue Bypass Reason', copy=False, readonly=True)
    overdue_bypass_user_id = fields.Many2one(
        'res.users', string='Overdue Bypass Approved By', copy=False, readonly=True,
    )
    overdue_bypass_date = fields.Datetime(string='Overdue Bypass Date', copy=False, readonly=True)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    def _overdue_control_candidates(self):
        """Documents still subject to the control (quotations, draft customer invoices)."""
        raise NotImplementedError()

    def _overdue_control_confirm(self):
        """Confirm or post the document (called by the bypass wizard)."""
        raise NotImplementedError()

    def _overdue_control_texts(self):
        """Translated ``blocked`` and ``missing_reason`` errors (``%(lines)s``) and the ``done_state``
        reached when the document is confirmed/posted."""
        raise NotImplementedError()

    # ------------------------------------------------------------------
    # Bypass field protection
    # ------------------------------------------------------------------

    def _check_bypass_field_write(self, vals):
        if any(vals.get(fname) for fname in BYPASS_FIELDS):
            if not self.env.su and not self.env.user.has_group(AUTHORIZER_GROUP):
                raise AccessError(_("Only credit authorizers can set a credit bypass authorization."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_bypass_field_write(vals)
        return super().create(vals_list)

    def write(self, vals):
        self._check_bypass_field_write(vals)
        return super().write(vals)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    @api.depends_context('uid', 'company')
    def _compute_overdue_control(self):
        candidates = self._overdue_control_candidates()
        for doc in self - candidates:
            doc.overdue_control_blocked = False
            doc.overdue_control_message = ''
            doc.overdue_control_can_view_invoices = False
        can_view = self.env.user.has_groups(COLLECTION_GROUPS)
        for doc, status in candidates._get_credit_control_statuses().items():
            doc.overdue_control_blocked = status['blocked']
            doc.overdue_control_message = status['message']
            doc.overdue_control_can_view_invoices = can_view and bool(status['lines'])

    @api.depends_context('uid')
    def _compute_can_edit_payment_term(self):
        self.can_edit_payment_term = self.env['res.partner']._can_manage_credit_limit()

    def _get_credit_control_statuses(self):
        """Overdue receivables + native credit limit status of each document, keyed by document."""
        Partner = self.env['res.partner']
        overdue = Partner._get_overdue_control_status_batch(
            [(doc.partner_id._origin.commercial_partner_id, doc.company_id._origin) for doc in self],
        )
        # Pair with ``self.sudo()`` (one shared prefetch set) so ``partner_credit_warning``
        # is computed in batch rather than once per document.
        return {
            doc: Partner._merge_credit_limit_status(
                overdue.get((doc.partner_id._origin.commercial_partner_id.id, doc.company_id._origin.id)),
                doc_sudo.partner_credit_warning,
            )
            for doc, doc_sudo in zip(self, self.sudo())
        }

    def _get_overdue_control_status(self):
        self.ensure_one()
        if not self._overdue_control_candidates():
            return self.env['res.partner']._empty_overdue_status()
        return self._get_credit_control_statuses()[self]

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_view_overdue_invoices(self):
        self.ensure_one()
        status = self._get_overdue_control_status()
        return self.partner_id._action_view_overdue_invoices(
            status['invoices'], lines=status['lines'], has_entries=status['has_entries'],
        )

    def action_open_credit_request_wizard(self):
        self.ensure_one()
        return self.env['account.credit.request.wizard']._get_action(self)

    def action_open_overdue_bypass_wizard(self):
        self.ensure_one()
        if not self.env.user.has_group(AUTHORIZER_GROUP):
            raise AccessError(_("You are not authorized to bypass the credit block."))
        status = self._get_overdue_control_status()
        if not status['blocked']:
            raise UserError(_("This document is not currently blocked by credit control."))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Bypass Credit Block'),
            'res_model': 'account.overdue.bypass.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_res_model': self._name,
                'default_res_id': self.id,
                'default_partner_id': self.partner_id.commercial_partner_id.id,
                'default_overdue_message': status['message'],
            },
        }

    def _apply_overdue_bypass(self, reason):
        self.ensure_one()
        self.write({
            'overdue_bypass_reason': reason,
            'overdue_bypass_user_id': self.env.user.id,
            'overdue_bypass_date': fields.Datetime.now(),
        })
        return self._overdue_control_confirm()

    # ------------------------------------------------------------------
    # Enforcement (called around action_confirm / _post)
    # ------------------------------------------------------------------

    def _check_overdue_control(self):
        """Raise for blocked documents; return the ``(document, status)`` bypassed by an authorizer."""
        candidates = self._overdue_control_candidates()
        if self.env.context.get('skip_overdue_control') or not candidates:
            return []
        blocked = [(doc, st) for doc, st in candidates._get_credit_control_statuses().items() if st['blocked']]
        if not blocked:
            return []
        texts = self._overdue_control_texts()
        if not self.env.user.has_group(AUTHORIZER_GROUP):
            raise UserError(texts['blocked'] % {'lines': self._overdue_control_lines(blocked)})
        missing = [(doc, st) for doc, st in blocked if not (doc.overdue_bypass_reason or '').strip()]
        if missing:
            raise UserError(texts['missing_reason'] % {'lines': self._overdue_control_lines(missing)})
        to_stamp = self.browse()
        for doc, _status in blocked:
            if not (doc.overdue_bypass_user_id and doc.overdue_bypass_date):
                to_stamp |= doc
        if to_stamp:
            to_stamp.write({
                'overdue_bypass_user_id': self.env.uid,
                'overdue_bypass_date': fields.Datetime.now(),
            })
        return blocked

    @api.model
    def _overdue_control_lines(self, entries):
        return "\n".join(
            "- %s: %s" % (doc.name if doc.name and doc.name != '/' else doc.partner_id.display_name, st['message'])
            for doc, st in entries
        )

    def _after_overdue_control(self, bypassed):
        """Log the bypasses and close the unblock requests of the documents now confirmed/posted."""
        texts = self._overdue_control_texts()
        for doc, status in bypassed:
            if doc.state == texts['done_state']:
                doc.message_post(
                    body=_(
                        "Credit block bypassed: %(message)s Reason: %(reason)s",
                        message=status['message'], reason=doc.overdue_bypass_reason.strip(),
                    ),
                    subtype_xmlid='mail.mt_note',
                )
        released = self.filtered(lambda doc: doc.state == texts['done_state'])
        self.env['account.credit.request.wizard']._close_pending_requests(released, _("Credit block released."))

    def _close_unblock_requests_if_cancelled(self):
        """A cancelled document no longer needs the authorizer: close its unblock requests."""
        self.env['account.credit.request.wizard']._close_pending_requests(
            self.filtered(lambda doc: doc.state == 'cancel'), _("Document cancelled."),
        )

    def _reset_overdue_bypass(self):
        self.filtered('overdue_bypass_reason').write({
            'overdue_bypass_reason': False,
            'overdue_bypass_user_id': False,
            'overdue_bypass_date': False,
        })
