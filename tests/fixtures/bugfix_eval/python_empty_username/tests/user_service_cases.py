from app.users import UserService


def test_create_valid_user() -> None:
    service = UserService()
    assert service.create("alice") is True
    assert service.users == ["alice"]
