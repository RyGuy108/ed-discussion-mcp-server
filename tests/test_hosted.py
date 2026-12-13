"""Hosted mode: streamable HTTP transport behind the single-owner OAuth flow."""
import base64
import hashlib
import json
import secrets
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.testclient import TestClient

from ed_api import EdAPI
from ed_service import EdService
from owner_auth import CLAUDE_CALLBACK, OwnerAuthError, OwnerOAuthProvider, redirect_allowed
from server import TOOL_NAMES, hosted_auth, make_server
from tests.fixtures import FakeEd

URL = "https://ed.example.test"
PASSWORD = "correct horse battery staple"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "MCP-Protocol-Version": "2025-06-18"}


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def rpc(method, params=None, id_=1):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


class Clock:
    def __init__(self):
        self.now = 1_900_000_000.0

    def __call__(self):
        return self.now


class HostedTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.provider = OwnerOAuthProvider(URL, PASSWORD, clock=self.clock)
        self.client = self.make_client(self.provider)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)

    @staticmethod
    def make_client(provider):
        service = EdService(EdAPI("fixture-token", transport=httpx.MockTransport(FakeEd())))
        app = make_server(service, provider).streamable_http_app()
        return TestClient(app, base_url=URL, follow_redirects=False)

    def register(self, redirect=CLAUDE_CALLBACK, method="none"):
        return self.client.post("/register", json={
            "redirect_uris": [redirect], "token_endpoint_auth_method": method,
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "client_name": "Claude"})

    def sign_in(self, client_id, password=PASSWORD, redirect=CLAUDE_CALLBACK):
        verifier, challenge = pkce()
        r = self.client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "st-1",
            "resource": f"{URL}/mcp"})
        self.assertEqual(r.status_code, 302, r.text)
        login = urlsplit(r.headers["location"])
        self.assertEqual(f"{login.scheme}://{login.netloc}{login.path}", f"{URL}/login")
        request = parse_qs(login.query)["request"][0]
        page = self.client.get("/login", params={"request": request})
        self.assertEqual(page.status_code, 200)
        self.assertIn("claude.ai", page.text)
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        # The sign-in POST redirects to Claude, so the page must allow that form target.
        self.assertIn("form-action 'self' https://claude.ai;", page.headers["content-security-policy"])
        r = self.client.post("/login", data={"request": request, "password": password})
        return r, verifier

    def token(self, client_id, **form):
        return self.client.post("/token", data={"client_id": client_id, **form})

    def full_flow(self):
        client_id = self.register().json()["client_id"]
        r, verifier = self.sign_in(client_id)
        query = parse_qs(urlsplit(r.headers["location"]).query)
        tokens = self.token(client_id, grant_type="authorization_code", code=query["code"][0],
                            redirect_uri=CLAUDE_CALLBACK, code_verifier=verifier).json()
        return client_id, tokens

    def call(self, token, body):
        headers = dict(MCP_HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post("/mcp", json=body, headers=headers)

    def test_unauthenticated_request_points_to_metadata(self):
        r = self.call(None, rpc("initialize"))
        self.assertEqual(r.status_code, 401)
        self.assertIn('resource_metadata="https://ed.example.test/.well-known/oauth-protected-resource/mcp"',
                      r.headers["www-authenticate"])
        meta = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(meta["resource"], f"{URL}/mcp")
        self.assertEqual(meta["authorization_servers"][0].rstrip("/"), URL)
        server = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(server["registration_endpoint"].endswith("/register"))
        self.assertEqual(self.client.get("/healthz").text, "ok")

    def test_full_sign_in_then_read_only_tools(self):
        _, tokens = self.full_flow()
        self.assertEqual(tokens["token_type"].lower(), "bearer")
        init = self.call(tokens["access_token"], rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}}))
        self.assertEqual(init.status_code, 200, init.text)
        listed = self.call(tokens["access_token"], rpc("tools/list", id_=2)).json()["result"]["tools"]
        self.assertEqual({t["name"] for t in listed}, TOOL_NAMES)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in listed))
        result = self.call(tokens["access_token"], rpc("tools/call", {
            "name": "list_courses", "arguments": {}}, id_=3)).json()["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(result["structuredContent"]["courses"][0]["id"], 311)

    def test_wrong_password_and_lockout(self):
        client_id = self.register().json()["client_id"]
        for _ in range(5):
            r, _ = self.sign_in(client_id, password="not the owner password")
            self.assertEqual(r.status_code, 401)
            self.assertNotIn("location", r.headers)
        r, _ = self.sign_in(client_id)
        self.assertEqual(r.status_code, 429)
        self.clock.now += 16 * 60
        r, _ = self.sign_in(client_id)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(r.headers["location"]).query)["state"], ["st-1"])

    def test_code_is_single_use_and_needs_pkce(self):
        client_id = self.register().json()["client_id"]
        r, verifier = self.sign_in(client_id)
        code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
        bad = self.token(client_id, grant_type="authorization_code", code=code,
                         redirect_uri=CLAUDE_CALLBACK, code_verifier="x" * 50)
        self.assertEqual(bad.status_code, 400)
        ok = self.token(client_id, grant_type="authorization_code", code=code,
                        redirect_uri=CLAUDE_CALLBACK, code_verifier=verifier)
        self.assertEqual(ok.status_code, 200)
        again = self.token(client_id, grant_type="authorization_code", code=code,
                           redirect_uri=CLAUDE_CALLBACK, code_verifier=verifier)
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["error"], "invalid_grant")

    def test_refresh_rotates_and_old_refresh_is_rejected(self):
        client_id, tokens = self.full_flow()
        r = self.token(client_id, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        self.assertEqual(r.status_code, 200, r.text)
        fresh = r.json()
        self.assertNotEqual(fresh["refresh_token"], tokens["refresh_token"])
        reused = self.token(client_id, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        self.assertEqual(reused.json()["error"], "invalid_grant")
        self.assertEqual(self.call(fresh["access_token"], rpc("tools/list")).status_code, 200)

    def test_access_token_expires(self):
        _, tokens = self.full_flow()
        self.clock.now += 61 * 60
        self.assertEqual(self.call(tokens["access_token"], rpc("tools/list")).status_code, 401)

    def test_tokens_survive_restart_but_not_password_change(self):
        client_id, tokens = self.full_flow()
        restarted = self.make_client(OwnerOAuthProvider(URL, PASSWORD, clock=self.clock))
        with restarted:
            r = restarted.post("/mcp", json=rpc("tools/list"),
                               headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"})
            self.assertEqual(r.status_code, 200)
            r = restarted.post("/token", data={"client_id": client_id, "grant_type": "refresh_token",
                                               "refresh_token": tokens["refresh_token"]})
            self.assertEqual(r.status_code, 200, r.text)
        changed = self.make_client(OwnerOAuthProvider(URL, PASSWORD + "!", clock=self.clock))
        with changed:
            r = changed.post("/mcp", json=rpc("tools/list"),
                             headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"})
            self.assertEqual(r.status_code, 401)

    def test_confidential_client_needs_its_secret(self):
        reg = self.register(method="client_secret_post").json()
        self.assertTrue(reg["client_secret"])
        r, verifier = self.sign_in(reg["client_id"])
        code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
        bad = self.token(reg["client_id"], grant_type="authorization_code", code=code,
                         redirect_uri=CLAUDE_CALLBACK, code_verifier=verifier, client_secret="nope")
        self.assertEqual(bad.status_code, 401)
        ok = self.token(reg["client_id"], grant_type="authorization_code", code=code,
                        redirect_uri=CLAUDE_CALLBACK, code_verifier=verifier,
                        client_secret=reg["client_secret"])
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_registration_only_for_known_redirects(self):
        self.assertEqual(self.register("https://evil.example/callback").status_code, 400)
        self.assertEqual(self.register("http://127.0.0.1:53111/callback").status_code, 201)
        forged = self.register().json()["client_id"].replace("c.", "c.x", 1)
        r = self.client.get("/authorize", params={
            "response_type": "code", "client_id": forged, "redirect_uri": CLAUDE_CALLBACK,
            "code_challenge": pkce()[1], "code_challenge_method": "S256"})
        self.assertEqual(r.status_code, 400)

    def test_tampered_or_expired_login_request(self):
        client_id = self.register().json()["client_id"]
        r = self.client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE_CALLBACK,
            "code_challenge": pkce()[1], "code_challenge_method": "S256"})
        request = parse_qs(urlsplit(r.headers["location"]).query)["request"][0]
        kind, body, mac = request.split(".")
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        payload["r"] = "https://evil.example/cb"
        evil = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        r = self.client.post("/login", data={"request": f"{kind}.{evil}.{mac}", "password": PASSWORD})
        self.assertEqual(r.status_code, 400)
        self.clock.now += 11 * 60
        r = self.client.post("/login", data={"request": request, "password": PASSWORD})
        self.assertEqual(r.status_code, 400)


class ConfigTests(unittest.TestCase):
    def test_redirect_allowlist(self):
        self.assertTrue(redirect_allowed(CLAUDE_CALLBACK))
        self.assertTrue(redirect_allowed("http://localhost:3118/callback"))
        self.assertTrue(redirect_allowed("http://[::1]:3118/callback"))
        self.assertFalse(redirect_allowed("https://claude.ai.evil.example/api/mcp/auth_callback"))
        self.assertFalse(redirect_allowed("http://localhost.evil.example/callback"))
        self.assertFalse(redirect_allowed("http://user@localhost/callback"))
        self.assertTrue(redirect_allowed("https://other.example/cb", frozenset({"https://other.example/cb"})))

    def test_hosted_settings_are_required_and_checked(self):
        with self.assertRaisesRegex(OwnerAuthError, "ED_MCP_PUBLIC_URL"):
            hosted_auth({})
        with self.assertRaisesRegex(OwnerAuthError, "https"):
            hosted_auth({"ED_MCP_PUBLIC_URL": "http://ed.example.test", "ED_MCP_OWNER_PASSWORD": PASSWORD})
        with self.assertRaisesRegex(OwnerAuthError, "bare origin"):
            hosted_auth({"ED_MCP_PUBLIC_URL": f"{URL}/mcp", "ED_MCP_OWNER_PASSWORD": PASSWORD})
        with self.assertRaisesRegex(OwnerAuthError, "16"):
            hosted_auth({"ED_MCP_PUBLIC_URL": URL, "ED_MCP_OWNER_PASSWORD": "short"})
        provider = hosted_auth({"ED_MCP_PUBLIC_URL": URL + "/", "ED_MCP_OWNER_PASSWORD": PASSWORD,
                                "ED_MCP_EXTRA_REDIRECT_URIS": "https://a.example/cb"})
        self.assertEqual(provider.resource, f"{URL}/mcp")
        self.assertEqual(provider.extra_redirects, frozenset({"https://a.example/cb"}))


if __name__ == "__main__":
    unittest.main()
