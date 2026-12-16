"""Safe worker/provider errors; never retain provider response bodies."""
class PermanentMediaError(Exception):
    pass


class PermanentProviderError(Exception):
    pass


class RetryableProviderError(Exception):
    def __init__(self, retry_after=30):
        self.retry_after = max(1, float(retry_after))
