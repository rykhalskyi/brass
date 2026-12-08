from app.config import RoutingSettings, get_settings


def test_routing_defaults():
    settings = RoutingSettings(_env_file=None)
    assert settings.enabled is False
    assert settings.embedding_model == "embedding-default"
    assert settings.embedding_dim == 1024
    assert settings.document_prefix == ""
    assert settings.query_prefix == ""
    assert settings.k == 3
    assert settings.sim_threshold == 0.35


def test_routing_env_prefix(monkeypatch):
    monkeypatch.setenv("ROUTING_ENABLED", "true")
    monkeypatch.setenv("ROUTING_SIM_THRESHOLD", "0.5")
    monkeypatch.setenv("ROUTING_K", "7")

    settings = RoutingSettings(_env_file=None)

    assert settings.enabled is True
    assert settings.sim_threshold == 0.5
    assert settings.k == 7


def test_settings_exposes_routing():
    assert get_settings().routing.embedding_model == "embedding-default"
