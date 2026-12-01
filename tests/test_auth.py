from app.extensions import db
from app.models import AuditLog
from tests.conftest import PASSWORD, login, logout, onboard, register, user_by_email


def test_register_creates_user_and_redirects_to_onboarding(app, client):
    r = register(client, "Ama@Example.com", name="Ama Mensah")
    assert r.status_code == 302 and r.headers["Location"].endswith("/onboarding/")
    with app.app_context():
        u = user_by_email("ama@example.com")  # email normalised to lower case
        assert u is not None and u.needs_onboarding
        assert u.password_hash != PASSWORD and u.password_hash.startswith("scrypt:")
        assert u.check_password(PASSWORD)


def test_register_rejects_duplicate_email(client):
    register(client, "dup@example.com")
    logout(client)
    r = register(client, "DUP@example.com")
    assert r.status_code == 200 and b"already exists" in r.data


def test_register_enforces_password_policy(app, client):
    r = register(client, "weak@example.com", password="short")
    assert r.status_code == 200 and b"at least 10 characters" in r.data
    r = register(client, "weak2@example.com", password="onlyletterslong")
    assert b"letters and numbers" in r.data
    with app.app_context():
        assert user_by_email("weak@example.com") is None


def test_register_requires_terms(client):
    r = client.post("/register", data={"full_name": "X Y", "email": "t@example.com",
                                        "password": PASSWORD, "confirm": PASSWORD})
    assert b"accept the terms" in r.data


def test_login_logout_flow(client):
    register(client, "user@example.com")
    logout(client)
    assert login(client, "user@example.com").status_code == 302
    r = client.get("/app/")
    assert r.headers["Location"].endswith("/onboarding/")
    logout(client)
    assert "/login" in client.get("/app/").headers["Location"]


def test_login_error_does_not_reveal_whether_email_exists(client):
    register(client, "real@example.com")
    logout(client)
    r1 = login(client, "real@example.com", "WrongPassw0rd")
    r2 = login(client, "ghost@example.com", "WrongPassw0rd")
    assert b"Incorrect email or password." in r1.data and b"Incorrect email or password." in r2.data


def test_account_lockout_after_repeated_failures(app, client):
    register(client, "lock@example.com")
    logout(client)
    for _ in range(app.config["LOGIN_MAX_ATTEMPTS"]):
        r = login(client, "lock@example.com", "WrongPassw0rd")
    assert b"Too many failed attempts" in r.data
    r = login(client, "lock@example.com")  # correct password still refused while locked
    assert r.status_code == 200 and b"Too many failed attempts" in r.data
    with app.app_context():
        actions = db.session.scalars(db.select(AuditLog.action)).all()
        assert "auth.locked" in actions and actions.count("auth.login_failed") >= 5


def test_logout_requires_post(client):
    register(client, "post@example.com")
    assert client.get("/logout").status_code == 405


def test_open_redirect_is_blocked(client):
    register(client, "redir@example.com")
    logout(client)
    for target in ("https://evil.example/phish", "//evil.example", "/\\evil.example"):
        r = client.post(f"/login?next={target}", data={"email": "redir@example.com", "password": PASSWORD})
        assert "evil.example" not in r.headers["Location"]
        logout(client)
    r = client.post("/login?next=/account/", data={"email": "redir@example.com", "password": PASSWORD})
    assert r.headers["Location"] == "/account/"


def test_deactivated_user_cannot_login(app, client):
    register(client, "gone@example.com")
    logout(client)
    with app.app_context():
        user_by_email("gone@example.com").active = False
        db.session.commit()
    assert b"deactivated" in login(client, "gone@example.com").data


def test_change_password(client):
    register(client, "pw@example.com")
    onboard(client, "PW Org")
    r = client.post("/account/password", data={"pw-current_password": PASSWORD, "pw-password": "AnotherPassw0rd9",
                                                "pw-confirm": "AnotherPassw0rd9"})
    assert r.status_code == 302
    logout(client)
    assert login(client, "pw@example.com", "AnotherPassw0rd9").status_code == 302


def test_change_password_rejects_wrong_current(client):
    register(client, "pw2@example.com")
    onboard(client, "PW2 Org")
    r = client.post("/account/password", data={"pw-current_password": "nope", "pw-password": "AnotherPassw0rd9",
                                                "pw-confirm": "AnotherPassw0rd9"})
    assert r.status_code == 400 and b"incorrect" in r.data
