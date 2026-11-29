import importlib
import os
import sys
import unittest


def _load_web(token):
    """(Re)import web.py with DASHBOARD_TOKEN set or unset, return the module."""
    sys.modules.pop("web", None)
    if token is None:
        os.environ.pop("DASHBOARD_TOKEN", None)
    else:
        os.environ["DASHBOARD_TOKEN"] = token
    import web  # noqa: E402
    importlib.reload(web)
    web.app.config["TESTING"] = True
    return web


class DashboardAuthTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("DASHBOARD_TOKEN", None)
        sys.modules.pop("web", None)

    def test_open_when_no_token_configured(self):
        web = _load_web(None)
        c = web.app.test_client()
        self.assertEqual(c.get("/api/status").status_code, 200)
        self.assertEqual(c.get("/").status_code, 200)

    def test_401_when_token_required_but_absent(self):
        web = _load_web("secret123")
        c = web.app.test_client()
        self.assertEqual(c.get("/api/status").status_code, 401)
        self.assertEqual(c.get("/").status_code, 401)
        self.assertEqual(c.get("/api/trades").status_code, 401)

    def test_401_on_wrong_token(self):
        web = _load_web("secret123")
        c = web.app.test_client()
        self.assertEqual(c.get("/api/status?token=nope").status_code, 401)

    def test_correct_token_sets_cookie_and_redirects(self):
        web = _load_web("secret123")
        c = web.app.test_client()
        r = c.get("/api/status?token=secret123")
        self.assertEqual(r.status_code, 302)  # redirect strips the secret from the URL
        self.assertIn("dash_auth", r.headers.get("Set-Cookie", ""))

    def test_cookie_authenticates_subsequent_requests(self):
        web = _load_web("secret123")
        c = web.app.test_client()
        c.get("/api/status?token=secret123")  # sets cookie on the client
        self.assertEqual(c.get("/api/status").status_code, 200)

    def test_redirect_preserves_other_query_args(self):
        web = _load_web("secret123")
        c = web.app.test_client()
        r = c.get("/api/trades?date=all&token=secret123")
        self.assertEqual(r.status_code, 302)
        # the non-token arg survives the auth redirect
        self.assertIn("date=all", r.headers.get("Location", ""))
        self.assertNotIn("token", r.headers.get("Location", ""))


if __name__ == "__main__":
    unittest.main()
