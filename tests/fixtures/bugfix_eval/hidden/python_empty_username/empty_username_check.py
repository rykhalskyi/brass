from app.users import UserService


def test_create_empty_username_is_rejected() -> None:
    service = UserService()
    assert service.create("") is False
    assert service.users == []
