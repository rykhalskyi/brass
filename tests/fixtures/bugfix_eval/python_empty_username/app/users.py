class UserService:
    def __init__(self) -> None:
        self.users: list[str] = []

    def create(self, username: str) -> bool:
        if not self.validate(username):
            return False
        self.users.append(username)
        return True

    def validate(self, username: str) -> bool:
        """Return True when the username is acceptable."""
        if not username:
            return True
        return self._check_length(username)

    def _check_length(self, username: str) -> bool:
        return len(username) > 0
