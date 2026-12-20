import base64
import json
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import parse_qs

import httpx
from django.test import TestCase

from syncer.adapters import DjangoCmsAdapter, JsonApiAdapter
from syncer.hashing import build_payload
from syncer.models import Appointment, AuthStatus, EventProfile, TargetChoice


def _make_fake_jwt(exp_dt: datetime) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": int(exp_dt.timestamp())}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.signature"


TERMIN_ADD_HTML = """
<form id="termin_form" method="post">
  <input type="hidden" name="csrfmiddlewaretoken" value="csrf-add-token">
  <input type="text" name="titel" value="">
  <input type="text" name="slug" value="">
  <input type="text" name="start_0" value="">
  <input type="text" name="start_1" value="">
  <input type="text" name="end_0" value="">
  <input type="text" name="end_1" value="">
  <input type="checkbox" name="ganztaegig">
  <textarea name="description_text"></textarea>
  <textarea name="body_text"></textarea>
  <textarea name="bezeichnung_adresse"></textarea>
  <select name="tags" multiple>
    <option value="4">Feuerwehr</option>
    <option value="5">Jugend</option>
  </select>
  <select name="pool" multiple>
    <option value="2">Monatsübung</option>
  </select>
  <input type="text" name="image" value="">
  <input type="text" name="image_text" value="">
  <input type="hidden" name="terminfile_set-TOTAL_FORMS" value="0">
  <input type="hidden" name="terminfile_set-INITIAL_FORMS" value="0">
  <input type="hidden" name="terminfile_set-MIN_NUM_FORMS" value="0">
  <input type="hidden" name="terminfile_set-MAX_NUM_FORMS" value="1000">
</form>
"""

TERMIN_CHANGE_HTML = TERMIN_ADD_HTML.replace(
    'name="image" value=""', 'name="image" value="99"'
).replace(
    'name="image_text" value=""', 'name="image_text" value="Existing caption"'
)


class DjangoCmsAdapterTests(TestCase):
    def setUp(self):
        self.profile = EventProfile.objects.create(
            name="Monatsübung",
            text="Details here",
            target_meta={"django_cms_tags": ["4"], "django_cms_pool": ["2"]},
        )
        self.appt = Appointment.objects.create(
            google_event_id="evt-cms",
            profile=self.profile,
            title="Monatsübung",
            start_at=datetime(2026, 6, 1, 17, 0, tzinfo=dt_timezone.utc),
            end_at=datetime(2026, 6, 1, 19, 0, tzinfo=dt_timezone.utc),
            location="Gerätehaus",
        )
        self.payload = build_payload(self.appt, TargetChoice.DJANGO_CMS)

    def test_login_create_update_delete_lifecycle(self):
        seen_posts = {}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path == "/admin/login/":
                return httpx.Response(
                    200,
                    text='<form method="post"><input name="csrfmiddlewaretoken" value="login-csrf"><input name="next" value="/admin/"></form>',
                    headers={"set-cookie": "csrftoken=login-csrf; Path=/"},
                )
            if request.method == "POST" and path == "/admin/login/":
                return httpx.Response(
                    302,
                    headers={"location": "/admin/", "set-cookie": "sessionid=fake-sess; Path=/"},
                )
            if request.method == "GET" and path == "/admin/":
                return httpx.Response(200, text="<h1>Site administration</h1>")
            if request.method == "GET" and path == "/admin/termine/termin/add/":
                return httpx.Response(200, text=TERMIN_ADD_HTML)
            if request.method == "POST" and path == "/admin/termine/termin/add/":
                seen_posts["create"] = parse_qs(request.content.decode())
                return httpx.Response(
                    302, headers={"location": "/admin/termine/termin/555/change/"}
                )
            if request.method == "GET" and path == "/admin/termine/termin/555/change/":
                return httpx.Response(200, text=TERMIN_CHANGE_HTML)
            if request.method == "POST" and path == "/admin/termine/termin/555/change/":
                seen_posts["update"] = parse_qs(request.content.decode())
                return httpx.Response(302, headers={"location": "/admin/termine/termin/"})
            if request.method == "GET" and path == "/admin/termine/termin/555/delete/":
                return httpx.Response(
                    200,
                    text='<form method="post"><input name="csrfmiddlewaretoken" value="del-csrf"></form>',
                )
            if request.method == "POST" and path == "/admin/termine/termin/555/delete/":
                seen_posts["delete"] = parse_qs(request.content.decode())
                return httpx.Response(302, headers={"location": "/admin/termine/termin/"})
            return httpx.Response(404)

        adapter = DjangoCmsAdapter(
            base_url="https://cms.example.test",
            transport=httpx.MockTransport(handler),
        )
        login_res = adapter.login("editor", "secret-pw")
        self.assertTrue(login_res.ok)

        create_res = adapter.create(login_res.auth_state, self.payload)
        self.assertTrue(create_res.ok)
        self.assertEqual(create_res.remote_id, "555")
        self.assertEqual(seen_posts["create"]["_continue"], ["1"])
        self.assertEqual(seen_posts["create"]["tags"], ["4"])
        self.assertEqual(seen_posts["create"]["pool"], ["2"])
        self.assertEqual(seen_posts["create"]["terminfile_set-MAX_NUM_FORMS"], ["1000"])

        update_res = adapter.update(login_res.auth_state, "555", self.payload)
        self.assertTrue(update_res.ok)
        # Existing django-filer image fields MUST be preserved on update!
        self.assertEqual(seen_posts["update"]["image"], ["99"])
        self.assertEqual(seen_posts["update"]["image_text"], ["Existing caption"])

        verify_res = adapter.verify_remote(login_res.auth_state, "555")
        self.assertIs(verify_res.exists, True)

        del_res = adapter.delete(login_res.auth_state, "555")
        self.assertTrue(del_res.ok)
        self.assertEqual(seen_posts["delete"]["post"], ["yes"])

    def test_create_validation_error_on_200(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, text=TERMIN_ADD_HTML)
            return httpx.Response(
                200,
                text='<p class="errornote">Please correct errors.</p><ul class="errorlist"><li>Slug already exists.</li></ul>',
            )

        adapter = DjangoCmsAdapter(
            base_url="https://cms.example.test",
            transport=httpx.MockTransport(handler),
        )
        res = adapter.create({"cookies": [{"name": "sessionid", "value": "x", "domain": "cms.example.test", "path": "/"}]}, self.payload)
        self.assertFalse(res.ok)
        self.assertIn("Slug already exists", res.error)

    def test_login_captcha_detected_cleanly(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text='<form><div class="g-recaptcha"></div></form>')

        adapter = DjangoCmsAdapter(
            base_url="https://cms.example.test",
            transport=httpx.MockTransport(handler),
        )
        res = adapter.login("editor", "pw")
        self.assertFalse(res.ok)
        self.assertIn("CAPTCHA", res.error)

    def test_verify_remote_handles_missing_302_404_and_auth_redirect(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/admin/termine/termin/10/change/":
                return httpx.Response(302, headers={"location": "/admin/"})
            if request.url.path == "/admin/termine/termin/11/change/":
                return httpx.Response(404)
            if request.url.path == "/admin/termine/termin/12/change/":
                return httpx.Response(302, headers={"location": "/admin/login/?next=/admin/"})
            return httpx.Response(200, text=TERMIN_CHANGE_HTML)

        adapter = DjangoCmsAdapter(
            base_url="https://cms.example.test",
            transport=httpx.MockTransport(handler),
        )
        auth = {"cookies": [{"name": "sessionid", "value": "x", "domain": "cms.example.test", "path": "/"}]}
        self.assertIs(adapter.verify_remote(auth, "10").exists, False)
        self.assertIs(adapter.verify_remote(auth, "11").exists, False)
        r_exp = adapter.verify_remote(auth, "12")
        self.assertIsNone(r_exp.exists)
        self.assertTrue(r_exp.auth_expired)
        self.assertIs(adapter.verify_remote(auth, "13").exists, True)


class JsonApiAdapterTests(TestCase):
    def setUp(self):
        self.appt = Appointment.objects.create(
            google_event_id="evt-api",
            title="Test Event",
            start_at=datetime(2026, 6, 1, 17, 0, tzinfo=dt_timezone.utc),
            end_at=datetime(2026, 6, 1, 19, 0, tzinfo=dt_timezone.utc),
            location="Town Hall",
            google_description="Hello world",
        )
        self.payload = build_payload(self.appt, TargetChoice.JSON_API)

    def test_login_create_update_delete_and_preserves_attachments(self):
        future_token = _make_fake_jwt(datetime.now(dt_timezone.utc) + timedelta(minutes=25))
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "POST" and path == "/appuserauthentication/login":
                return httpx.Response(
                    200,
                    json={
                        "userId": "user-1",
                        "organizationIds": ["org-1"],
                        "favoriteOrganizationId": None,
                        "type": "Success",
                        "accessToken": future_token,
                        "refreshToken": "ref-1",
                        "refreshTokenValidUntil": "2027-01-18T12:00:00Z",
                    },
                )
            if request.method == "GET" and path == "/appusers/user-1/organizations":
                captured["auth_header"] = request.headers.get("authorization")
                return httpx.Response(200, json=[{"id": "org-1"}])
            if request.method == "POST" and path == "/posts/":
                captured["create_query"] = dict(request.url.params)
                captured["create_body"] = json.loads(request.content.decode())
                return httpx.Response(200, json={**captured["create_body"], "createdOn": "2026-12-18T12:00:00Z"})
            if request.method == "GET" and path.startswith("/posts/"):
                pid = path.split("/")[-1]
                return httpx.Response(
                    200,
                    json={
                        "id": pid,
                        "organizationId": "org-1",
                        "createdOn": "2026-12-18T12:00:00Z",
                        "scheduledPublishDate": None,
                        "attachments": [{"id": "att-1", "type": "Picture"}],
                    },
                )
            if request.method == "PUT" and path == "/posts/":
                captured["update_body"] = json.loads(request.content.decode())
                return httpx.Response(200, json=captured["update_body"])
            if request.method == "DELETE" and path.startswith("/posts/"):
                return httpx.Response(200, json=True)
            return httpx.Response(404)

        adapter = JsonApiAdapter(
            base_url="https://api.example.test",
            origin="https://web.example.test",
            disable_push=True,
            send_to_newspaper=False,
            transport=httpx.MockTransport(handler),
        )
        login_res = adapter.login("user@example.test", "pw")
        self.assertTrue(login_res.ok)
        self.assertEqual(captured["auth_header"], f"Bearer {future_token}")

        create_res = adapter.create(login_res.auth_state, self.payload)
        self.assertTrue(create_res.ok)
        self.assertEqual(captured["create_query"]["disablePushNotifications"], "true")
        self.assertEqual(captured["create_body"]["externalId"], "evt-api")
        self.assertEqual(captured["create_body"]["type"], "Event")

        update_res = adapter.update(login_res.auth_state, create_res.remote_id, self.payload)
        self.assertTrue(update_res.ok)
        # Existing attachments and createdOn MUST be preserved!
        self.assertEqual(captured["update_body"]["attachments"], [{"id": "att-1", "type": "Picture"}])
        self.assertEqual(captured["update_body"]["createdOn"], "2026-12-18T12:00:00Z")

        del_res = adapter.delete(login_res.auth_state, create_res.remote_id)
        self.assertTrue(del_res.ok)

    def test_expired_jwt_detected_locally(self):
        expired_token = _make_fake_jwt(datetime.now(dt_timezone.utc) - timedelta(minutes=5))
        adapter = JsonApiAdapter(
            base_url="https://api.example.test",
            transport=httpx.MockTransport(lambda req: httpx.Response(500)),
        )
        check = adapter.check_auth({"accessToken": expired_token, "userId": "u1"})
        self.assertEqual(check.status, AuthStatus.EXPIRED)

    def test_push_notification_flag_on_create_and_disable_on_update(self):
        queries = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "POST" and path == "/posts/":
                queries.append(("POST", dict(request.url.params)))
                body = json.loads(request.content.decode())
                return httpx.Response(200, json={**body, "createdOn": "2026-12-19T20:41:54Z"})
            if request.method == "GET" and path.startswith("/posts/"):
                pid = path.split("/")[-1]
                return httpx.Response(
                    200,
                    json={
                        "id": pid,
                        "organizationId": "org-jugend",
                        "createdOn": "2026-12-19T20:41:54Z",
                        "scheduledPublishDate": None,
                        "attachments": [],
                    },
                )
            if request.method == "PUT" and path == "/posts/":
                queries.append(("PUT", dict(request.url.params)))
                return httpx.Response(200, json=json.loads(request.content.decode()))
            return httpx.Response(404)

        adapter = JsonApiAdapter(
            target=TargetChoice.JSON_API_JUGEND,
            base_url="https://api.example.test",
            origin="https://web.example.test",
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(adapter.target, TargetChoice.JSON_API_JUGEND)

        self.appt.override_heimat_info_target = TargetChoice.JSON_API_JUGEND
        self.appt.override_heimat_info_push = True
        self.appt.save()

        payload_with_push = build_payload(self.appt, TargetChoice.JSON_API_JUGEND)
        res_create = adapter.create(
            {"accessToken": "tok", "organizationId": "org-jugend"}, payload_with_push
        )
        self.assertTrue(res_create.ok)
        self.assertEqual(queries[0], ("POST", {"sendToNewspaperResponsible": "false", "disablePushNotifications": "false"}))

        # Now disable push on update (matches jugend-disable-push.hal)
        self.appt.override_heimat_info_push = False
        self.appt.save()
        payload_without_push = build_payload(self.appt, TargetChoice.JSON_API_JUGEND)
        res_update = adapter.update(
            {"accessToken": "tok", "organizationId": "org-jugend"},
            res_create.remote_id,
            payload_without_push,
        )
        self.assertTrue(res_update.ok)
        self.assertEqual(queries[1], ("PUT", {"sendToNewspaperResponsible": "false", "disablePushNotifications": "true"}))

    def test_verify_remote_existence_and_missing(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/posts/exists-1":
                return httpx.Response(200, json={"id": "exists-1"})
            if request.url.path == "/posts/missing-404":
                return httpx.Response(404)
            if request.url.path == "/posts/missing-204":
                return httpx.Response(204)
            if request.url.path == "/posts/expired-401":
                return httpx.Response(401)
            return httpx.Response(500)

        adapter = JsonApiAdapter(
            base_url="https://api.example.test",
            transport=httpx.MockTransport(handler),
        )
        auth = {"accessToken": "tok"}
        self.assertIs(adapter.verify_remote(auth, "exists-1").exists, True)
        self.assertIs(adapter.verify_remote(auth, "missing-404").exists, False)
        self.assertIs(adapter.verify_remote(auth, "missing-204").exists, False)
        r_exp = adapter.verify_remote(auth, "expired-401")
        self.assertIsNone(r_exp.exists)
        self.assertTrue(r_exp.auth_expired)
