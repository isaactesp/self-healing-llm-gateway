def test_healthz_does_not_need_metadata(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_routes_use_the_openai_error_shape(client):
    response = client.get("/nope")

    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Not Found"


def test_unexpected_errors_do_not_leak_details(client, providers, metadata_headers, monkeypatch):
    async def explode(params):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(providers[0], "complete", explode)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        headers=metadata_headers,
    )

    assert response.status_code == 500
    assert response.json()["error"]["message"] == "Internal gateway error"
