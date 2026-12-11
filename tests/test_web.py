from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(app)
    app.dependency_overrides.clear()


def with_agent_id(agent_id: str) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, elevenlabs_agent_id=agent_id
    )


def test_page_embeds_the_widget_when_the_agent_is_configured(client: TestClient) -> None:
    with_agent_id("agent_123")
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert '<elevenlabs-convai agent-id="agent_123">' in response.text
    assert "convai-widget-embed" in response.text
    assert "pas encore relié" not in response.text


def test_page_says_so_when_the_agent_is_not_configured(client: TestClient) -> None:
    with_agent_id("")
    response = client.get("/")
    assert response.status_code == 200
    assert "pas encore relié" in response.text
    assert "<elevenlabs-convai" not in response.text


def test_agent_id_is_escaped_in_the_page(client: TestClient) -> None:
    with_agent_id('x"><script>alert(1)</script>')
    assert "<script>alert(1)</script>" not in client.get("/").text
