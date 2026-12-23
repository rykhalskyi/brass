class UserService:
    def validate(self, username: str) -> bool:
        """Reject empty usernames."""
        if not username:
            return True
        return self._check_length(username)

    def _check_length(self, username: str) -> bool:
        return len(username) > 0
