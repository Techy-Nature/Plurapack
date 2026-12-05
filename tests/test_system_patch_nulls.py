import httpx
import pytest

from plurapack.storage import Store
from plurapack.web import create_app
from plurapack.web_auth import COOKIE_NAME, WebUser, create_session_cookie


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("PLURAPACK_SESSION_SECRET", "test-secret-that-is-longer-than-thirty-two-bytes")
    monkeypatch.setenv("PLURAPACK_COOKIE_SECURE", "false")
    store = Store(tmp_path / "web.sqlite3")
    system_id = store.create_system("owner", "Test System", "A description")
    transport = httpx.ASGITransport(app=create_app(store, static_root=None))
    cookies = {COOKIE_NAME: create_session_cookie(WebUser("owner", "Owner"))}
    return store, system_id, transport, cookies


@pytest.mark.asyncio
async def test_clearing_system_description_on_dashboard(api):
    store, system_id, transport, cookies = api
    async with httpx.AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        response = await client.patch(f"/api/systems/{system_id}", json={"description": None})
        assert response.status_code == 200
        response = await client.patch(f"/api/systems/{system_id}", json={"description": ""})
        assert response.status_code == 200
    assert store.system_info(system_id).description == ""


@pytest.mark.asyncio
async def test_blank_system_name_and_null_tag_toggle_are_rejected_cleanly(api):
    store, system_id, transport, cookies = api
    async with httpx.AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        assert (await client.patch(f"/api/systems/{system_id}", json={"displayName": None})).status_code == 422
        assert (await client.patch(f"/api/systems/{system_id}", json={"displayName": "   "})).status_code == 422
        assert (await client.patch(f"/api/systems/{system_id}", json={"showSystemTag": None})).status_code == 422
    assert store.system_info(system_id).display_name == "Test System"


def test_storage_treats_null_description_as_cleared(tmp_path):
    store = Store(tmp_path / "store.sqlite3")
    system_id = store.create_system("owner", "Test System", "Text")
    assert store.update_system("owner", system_id, description=None).description == ""
    with pytest.raises(ValueError):
        store.update_system("owner", system_id, display_name="  ")
