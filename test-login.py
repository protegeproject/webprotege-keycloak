#!/usr/bin/env python3
"""Integration test for sign-up, login and password emails.

Starts the image together with Mailpit, then goes through the login pages the
way a browser would, following the links in the emails that Keycloak sends.

Usage: ./test-login.py [image]     (default: protegeproject/webprotege-keycloak:test)

Needs Docker and Python 3 only. Everything it starts is removed on exit.
"""
import base64
import html
import http.cookiejar
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "protegeproject/webprotege-keycloak:test"
MAILPIT_IMAGE = "axllent/mailpit:v1.29.5"
NAME = "keycloak-login-test"
KEYCLOAK, MAILPIT = NAME + "-keycloak", NAME + "-mailpit"
PORT, MAIL_PORT = 18180, 18125
BASE = f"http://localhost:{PORT}/keycloak"
REALM = BASE + "/realms/webprotege"
MAIL = f"http://localhost:{MAIL_PORT}/api/v1"
APP = f"http://localhost:{PORT}/app"
PASSWORD = "Test-pass-1"
MIGRATED_NOTICE = "Your account has been migrated"

failures = 0


def check(description, ok, detail=""):
    global failures
    failures += not ok
    print(f"  {'PASS' if ok else 'FAIL'}: {description}" + ("" if ok else f"\n        {detail}"), flush=True)


def docker(*args, check=True):
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]}: {result.stderr.strip()}")
    return result


def kcadm(*args, check=True):
    return docker("exec", KEYCLOAK, "/opt/keycloak/bin/kcadm.sh", *args, "--server", "http://localhost:8080/keycloak",
                  "--realm", "master", "--user", "admin", "--password", "password", check=check)


def cleanup():
    docker("rm", "-fv", KEYCLOAK, MAILPIT, check=False)
    docker("network", "rm", NAME, check=False)


def start():
    cleanup()
    docker("network", "create", NAME)
    docker("run", "-d", "--name", MAILPIT, "--network", NAME, "--network-alias", "mailpit",
           "-p", f"127.0.0.1:{MAIL_PORT}:8025", MAILPIT_IMAGE)
    docker("run", "-d", "--name", KEYCLOAK, "--network", NAME, "-p", f"127.0.0.1:{PORT}:8080",
           "-e", "KC_HTTP_RELATIVE_PATH=/keycloak", "-e", "KEYCLOAK_ADMIN=admin", "-e", "KEYCLOAK_ADMIN_PASSWORD=password",
           "-e", f"SERVER_HOST=localhost:{PORT}", IMAGE)
    deadline = time.time() + 120
    while time.time() < deadline:
        # The last thing that the entrypoint sets up is the role for new users
        realm = kcadm("get", "realms/webprotege", "--fields", "attributes(frontendUrl)", check=False).stdout
        roles = kcadm("get-roles", "-r", "webprotege", "--rname", "default-roles-webprotege", "--cclientid", "webprotege",
                      check=False).stdout
        if BASE in realm and "ProjectCreator" in roles:
            return
        time.sleep(1)
    raise RuntimeError("Keycloak did not start:\n" + docker("logs", "--tail", "40", KEYCLOAK).stdout)


class StopAtApp(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None if newurl.startswith(APP) else super().redirect_request(req, fp, code, msg, headers, newurl)


class Browser:
    def __init__(self):
        # Keycloak marks its cookies as secure for localhost. Browsers accept that over HTTP, Python has to be told.
        cookies = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies), StopAtApp)
        self.page = self.url = ""

    def open(self, url, fields=None):
        data = urllib.parse.urlencode(fields).encode() if fields is not None else None
        try:
            response = self.opener.open(urllib.parse.urljoin(self.url, url), data, timeout=20)
            self.url = response.geturl()
        except urllib.error.HTTPError as e:
            response = e
            self.url = e.headers.get("Location") or e.geturl()
        self.page = response.read().decode()
        return self

    def link(self, pattern):
        found = re.search(rf'href="([^"]*{pattern}[^"]*)"', self.page)
        if not found:
            raise RuntimeError(f"No link to {pattern} on: {self.text()}")
        return self.open(html.unescape(found.group(1)))

    def submit(self, **fields):
        return self.open(html.unescape(re.search(r'<form[^>]*action="([^"]+)"', self.page).group(1)), fields)

    def fields(self):
        return re.findall(r'<input[^>]*name="([^"]+)"', self.page)

    def text(self):
        body = re.sub(r"(?s)<(script|style|head)\b.*?</\1>", "", self.page)
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()

    def login_page(self):
        return self.open(REALM + "/protocol/openid-connect/auth?" + urllib.parse.urlencode(
            {"client_id": "webprotege", "redirect_uri": APP, "response_type": "code", "scope": "openid"}))

    def login(self, email, password):
        return self.login_page().submit(username=email, password=password)

    def signed_in(self):
        return self.url.startswith(APP) and "code=" in self.url

    def follow_email(self, link, password):
        """Opens a link from an email and does what the pages ask for."""
        self.open(link)
        for _ in range(4):
            if "password-new" in self.fields():
                self.submit(**{"password-new": password, "password-confirm": password})
            elif not self.signed_in() and "action-token" in self.page:
                self.link("action-token")
            else:
                break
        return self

    def token(self):
        code = urllib.parse.parse_qs(urllib.parse.urlparse(self.url).query)["code"][0]
        fields = {"grant_type": "authorization_code", "client_id": "webprotege", "code": code, "redirect_uri": APP}
        with urllib.request.urlopen(REALM + "/protocol/openid-connect/token", urllib.parse.urlencode(fields).encode()) as r:
            payload = json.load(r)["access_token"].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=="))


def emails(address, count=1):
    """Subjects and links of the emails to an address, oldest first. Waits until there are as many as expected."""
    for _ in range(20):
        with urllib.request.urlopen(MAIL + "/messages?limit=200") as r:
            found = [m for m in json.load(r)["messages"] if m["To"][0]["Address"] == address]
        if len(found) >= count:
            break
        time.sleep(0.5)
    result = []
    for message in reversed(found):
        with urllib.request.urlopen(MAIL + "/message/" + message["ID"]) as r:
            result.append((message["Subject"], re.search(r"https?://\S+action-token\S+", json.load(r)["Text"]).group(0)))
    return result


def sign_up(email):
    browser = Browser().login_page().link("registration")
    fields = {"email": email, "firstName": "Test", "lastName": "User"}
    if "password" in browser.fields():
        fields.update({"password": PASSWORD, "password-confirm": PASSWORD})
    return browser.submit(**fields)


def create_user(email, *settings):
    args = [a for s in (f"username={email}", f"email={email}", "enabled=true", *settings) for a in ("-s", s)]
    kcadm("create", "users", "-r", "webprotege", *args)


def test_sign_up():
    print("Sign-up")
    email = "new@example.org"
    browser = sign_up(email)
    check("no login before the email is verified", not browser.signed_in(), browser.url)
    sent = emails(email)
    check("one verification email", [s for s, _ in sent] == ["Verify email"], sent)
    browser.follow_email(sent[0][1], PASSWORD)
    check("the email link ends in the application", browser.signed_in(), browser.text())
    browser = Browser().login(email, PASSWORD)
    check("login works", browser.signed_in(), browser.text())
    token = browser.token()
    check("token names the user", token.get("preferred_username") == email, token)
    check("email is verified", token.get("email_verified") is True, token)
    check("new users may create projects",
          "ProjectCreator" in token.get("resource_access", {}).get("webprotege", {}).get("roles", []), token)
    browser = Browser().login(email, "wrong")
    check("wrong password is refused", not browser.signed_in() and "Invalid" in browser.text(), browser.text())


def test_login_before_verification():
    print("Login before the verification email is opened")
    email = "early@example.org"
    browser = sign_up(email)
    early = Browser().login(email, PASSWORD)
    check("login is refused", not early.signed_in(), early.url)
    check("user is not told that the account was migrated", MIGRATED_NOTICE not in early.text(), early.text())
    time.sleep(2)
    sent = emails(email)
    check("no password reset email", all(s == "Verify email" for s, _ in sent), sent)
    browser.follow_email(sent[-1][1], PASSWORD)
    browser = Browser().login(email, PASSWORD)
    check("the verification email still works", browser.signed_in(), browser.text())


def test_migrated_user():
    print("Migrated user")
    email = "migrated@example.org"
    # The same settings as in webprotege-user-migration-tool
    create_user(email, "emailVerified=false", 'attributes.mongo_migrated=["true"]', 'attributes.webprotege_username=["Old Name"]')
    browser = Browser().login(email, "old password")
    check("user is told about the migration", MIGRATED_NOTICE in browser.text(), browser.text())
    sent = emails(email)
    check("one password reset email", [s for s, _ in sent] == ["Reset password"], sent)
    browser = Browser().follow_email(sent[0][1], PASSWORD)
    if not browser.signed_in():
        sent = emails(email, 2)
        print(f"  INFO: second email needed: {sent[-1][0]}")
        browser.follow_email(sent[-1][1], PASSWORD)
    browser = Browser().login(email, PASSWORD)
    check("login works with the new password", browser.signed_in(), browser.text())
    if browser.signed_in():
        token = browser.token()
        check("token has the old WebProtege user name", token.get("preferred_username") == "Old Name", token)


def test_user_without_password():
    print("User without a password who was not migrated")
    email = "nopassword@example.org"
    create_user(email, "emailVerified=true")
    browser = Browser().login(email, "anything")
    check("login is refused", not browser.signed_in() and "Invalid" in browser.text(), browser.text())
    time.sleep(2)
    check("no email", not emails(email, 0), emails(email, 0))


def test_forgot_password():
    print("Forgot password")
    email = "forgetful@example.org"
    create_user(email, "emailVerified=true")
    kcadm("set-password", "-r", "webprotege", "--username", email, "--new-password", PASSWORD)
    Browser().login_page().link("reset-credentials").submit(username=email)
    sent = emails(email)
    check("one password reset email", [s for s, _ in sent] == ["Reset password"], sent)
    Browser().follow_email(sent[0][1], "Test-pass-2")
    check("new password works", Browser().login(email, "Test-pass-2").signed_in())
    check("old password is refused", not Browser().login(email, PASSWORD).signed_in())


def main():
    print(f"Testing {IMAGE}")
    try:
        start()
        for test in (test_sign_up, test_login_before_verification, test_migrated_user, test_user_without_password,
                     test_forgot_password):
            try:
                test()
            except Exception as e:
                check(f"{test.__name__} runs to the end", False, repr(e))
    finally:
        cleanup()
    print(f"{failures} check(s) failed." if failures else "All checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
