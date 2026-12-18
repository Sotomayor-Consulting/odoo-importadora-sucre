from odoo import models

from ..const import COLLECTIONS_GROUP


class AccountPayment(models.Model):
    _inherit = 'account.payment'

    def _compute_stat_buttons_from_reconciliation(self):
        """Read-only customer payment roles (Invoice from Sales Orders, Collections) have no accounting
        group: the native stat buttons read bank statement lines and bills, so compute them as
        superuser for those users only. It yields ids and counts; opening the records still applies
        the user's access rights. Other users keep the native behavior."""
        user = self.env.user
        if (
            not self.env.su
            and user.has_group(COLLECTIONS_GROUP)
            and not user.has_group('account.group_account_invoice')
            and not user.has_group('account.group_account_readonly')
        ):
            return super(AccountPayment, self.sudo())._compute_stat_buttons_from_reconciliation()
        return super()._compute_stat_buttons_from_reconciliation()
