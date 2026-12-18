# XML-IDs shared by models, wizards and views: change them here only.

# Credit Authorizer: credit limits, payment terms, exemptions and block bypass.
AUTHORIZER_GROUP = 'account_overdue_control.group_overdue_control_bypass'
# Salespeople who post the invoices of their sales orders without the Invoicing rights.
SALE_INVOICING_GROUP = 'account_overdue_control.group_sale_invoice_from_order'
# Users who may read customer receivables (``has_groups`` spec: any of them).
COLLECTION_GROUPS = (
    'account.group_account_readonly,account.group_account_invoice,'
    'account_overdue_control.group_credit_collections'
)
# Activity used for credit conditions and unblock requests to an authorizer.
CREDIT_REQUEST_ACTIVITY = 'account_overdue_control.mail_activity_type_credit_request'
