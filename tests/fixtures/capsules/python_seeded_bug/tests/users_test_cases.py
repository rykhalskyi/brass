from app.users import UserService


def test_empty_username_is_rejected():
    svc = UserService()
    assert svc.validate("") is False
