from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings


class FakeSock:
    def __init__(self, port):
        self.port = port

    def getsockname(self):
        return ("172.18.0.3", self.port)


def agent_response(status=200, body=None, text=None):
    resp = Mock(status_code=status)
    if body is None and text is not None:
        resp.json.side_effect = ValueError("no json")
        resp.text = text
    else:
        resp.json.return_value = body
        resp.text = ""
    return resp


@override_settings(DISK_AGENT_URL="http://agent:8765", DISK_AGENT_TOKEN="secret", DISK_LOCAL_PORT=8001)
class DiskProxyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("tester", password="pw")
        self.client.force_login(self.user)

    def lan(self):
        return {"gunicorn.socket": FakeSock(8000)}

    def local(self):
        return {"gunicorn.socket": FakeSock(8001)}

    def test_requires_login(self):
        self.client.logout()
        with patch("api.disk.requests.request") as request:
            self.assertEqual(self.client.get("/api/disk/summary/").status_code, 403)
            self.assertEqual(self.client.post("/api/disk/jobs/", {}, content_type="application/json").status_code, 403)
            self.assertEqual(self.client.get("/api/disk/status/").status_code, 403)
        request.assert_not_called()

    def test_get_passthrough(self):
        with patch("api.disk.requests.request", return_value=agent_response(200, {"total": 5})) as request:
            resp = self.client.get("/api/disk/files/?limit=10&sort=size", **self.lan())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"total": 5})
        self.assertEqual(resp["Cache-Control"], "no-store")
        args, kwargs = request.call_args
        self.assertEqual(args, ("GET", "http://agent:8765/files"))
        self.assertEqual(kwargs["headers"]["X-Agent-Token"], "secret")
        self.assertEqual(dict(kwargs["params"]), {"limit": ["10"], "sort": ["size"]})

    def test_job_detail_route(self):
        with patch("api.disk.requests.request", return_value=agent_response(200, {"id": "ab12"})) as request:
            resp = self.client.get("/api/disk/jobs/ab12/", **self.lan())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(request.call_args.args, ("GET", "http://agent:8765/jobs/ab12"))

    def test_post_scan_passes_status_and_json(self):
        with patch("api.disk.requests.request", return_value=agent_response(202, {"state": "running"})) as request:
            resp = self.client.post("/api/disk/scan/", {"a": 1}, content_type="application/json", **self.lan())
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(request.call_args.kwargs["json"], {"a": 1})

    def test_conflict_passthrough(self):
        body = {"detail": "Refused", "problems": [{"path": "C:/x", "reason": "changed since the last scan, rescan first"}]}
        with patch("api.disk.requests.request", return_value=agent_response(409, body)):
            resp = self.client.post("/api/disk/estimate/", {"items": []}, content_type="application/json", **self.lan())
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json(), body)

    def test_non_json_body_is_wrapped(self):
        with patch("api.disk.requests.request", return_value=agent_response(500, text="boom")):
            resp = self.client.get("/api/disk/summary/")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {"detail": "boom"})

    def test_empty_body_passes_as_204(self):
        with patch("api.disk.requests.request", return_value=agent_response(204, text="")):
            resp = self.client.get("/api/disk/history/")
        self.assertEqual(resp.status_code, 204)

    def test_action_refused_from_lan_port(self):
        with patch("api.disk.requests.request") as request:
            for method, path in [("post", "/api/disk/jobs/"), ("post", "/api/disk/jobs/ab12/cancel/"),
                                 ("post", "/api/disk/recycle-bin/empty/")]:
                resp = getattr(self.client, method)(path, {}, content_type="application/json", **self.lan())
                self.assertEqual(resp.status_code, 403, path)
                self.assertIn("http://localhost:8001/", resp.json()["detail"])
            self.assertEqual(self.client.post("/api/disk/jobs/", {}, content_type="application/json").status_code, 403)
        request.assert_not_called()

    def test_action_allowed_on_local_port(self):
        with patch("api.disk.requests.request", return_value=agent_response(201, {"id": "ab12"})) as request:
            resp = self.client.post("/api/disk/jobs/", {"action": "recycle"}, content_type="application/json",
                                    **self.local())
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(request.call_args.args, ("POST", "http://agent:8765/jobs"))

    def test_status_can_act(self):
        with patch("api.disk.clients.health", return_value={"ok": True}):
            lan = self.client.get("/api/disk/status/", **self.lan()).json()
            local = self.client.get("/api/disk/status/", **self.local()).json()
            plain = self.client.get("/api/disk/status/").json()
        self.assertFalse(lan["can_act"])
        self.assertTrue(local["can_act"])
        self.assertFalse(plain["can_act"])
        self.assertEqual(local["local_url"], "http://localhost:8001/")
        self.assertTrue(local["agent"]["ok"])

    def test_unknown_route_404(self):
        with patch("api.disk.requests.request") as request:
            self.assertEqual(self.client.get("/api/disk/nope/").status_code, 404)
            self.assertEqual(self.client.delete("/api/disk/jobs/ab12/").status_code, 404)
            self.assertEqual(self.client.get("/api/disk/jobs/ab12/cancel/").status_code, 404)
        request.assert_not_called()

    def test_timeouts(self):
        from api import disk

        # Submitting runs the agent's preflight, which walks every selected folder: up to just below
        # gunicorn's 600 s. The agent waits up to 60 s for the NAS, so destinations/ gets more than that.
        self.assertEqual(disk.match_route("POST", "jobs/"), (True, 590))
        self.assertEqual(disk.match_route("POST", "recycle-bin/empty/"), (True, 590))
        self.assertEqual(disk.match_route("GET", "destinations/"), (False, 90))
        with patch("api.disk.requests.request", return_value=agent_response(201, {"id": "ab12"})) as request:
            self.client.post("/api/disk/jobs/", {"action": "recycle"}, content_type="application/json", **self.local())
        self.assertEqual(request.call_args.kwargs["timeout"], 590)

    def test_agent_down_503(self):
        with patch("api.disk.requests.request", side_effect=requests.ConnectionError("refused")):
            resp = self.client.get("/api/disk/summary/", **self.lan())
        self.assertEqual(resp.status_code, 503)
        self.assertIn("disk agent", resp.json()["detail"])
