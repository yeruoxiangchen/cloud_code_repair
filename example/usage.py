def billed_tokens(receipts):
    """Return billable tokens from (request_id, tokens) receipts."""
    return sum(tokens for _, tokens in receipts)
