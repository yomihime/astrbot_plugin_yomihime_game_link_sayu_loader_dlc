from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_account_projection import project_cn_account_tokens, project_os_account_tokens


class AccountProjectionTests(unittest.TestCase):
    account = "00017"
    submitted = "test-submitted-session"
    cookie = "yglc1_" + "1" * 64
    session = "ygls1_" + "2" * 64
    login = "ygll1_" + "3" * 64
    mid = "test-account-alias"

    def project(self, **fields):
        return project_os_account_tokens(self.account, self.submitted, **fields)

    def test_domestic_aliases_are_ordered_and_session_free(self):
        for v2_cookie in (True, False):
            for v2_login in (None, True, False):
                for mid in (None, "issued_mid"):
                    cookie = ("v2_" if v2_cookie else "") + self.cookie
                    login = None if v2_login is None else ("v2_" if v2_login else "") + self.login
                    result = project_cn_account_tokens(
                        self.account, self.mid, cookie_token=cookie, mid=mid, ltoken=login,
                    )
                    expected = [("account_id", self.account), ("cookie_token", cookie)]
                    if v2_cookie:
                        expected.extend([("account_id_v2", self.account), ("cookie_token_v2", cookie),
                                         ("account_mid_v2", mid or self.mid)])
                    if login:
                        expected.extend([("ltuid", self.account), ("ltoken", login)])
                    if v2_login:
                        expected.extend([("ltuid_v2", self.account), ("ltoken_v2", login),
                                         ("ltmid_v2", mid or self.mid)])
                    self.assertEqual(list(result["cookies"].items()), expected)
                    self.assertEqual(result["cookie_token_name"], "cookie_token_v2" if v2_cookie else "cookie_token")
        self.assertEqual(project_cn_account_tokens(self.account, self.mid, cookie_token=None), -999)

    def test_confirmed_scalar_cookie_keeps_current_session_and_account_spelling(self):
        result = self.project(cookie_token=self.cookie)
        self.assertEqual(list(result), ["uid", "cookie_token", "cookie_token_name", "cookies"])
        self.assertEqual(result["uid"], self.account)
        self.assertEqual(result["cookie_token"], self.cookie)
        self.assertEqual(result["cookie_token_name"], "cookie_token")
        self.assertEqual(list(result["cookies"].items()), [
            ("stuid", self.account), ("stoken", self.submitted),
            ("cookie_token", self.cookie), ("account_id", self.account),
        ])

    def test_cookie_and_login_token_versions_are_independent(self):
        for cookie_version in ("", "v2_"):
            for login_version in ("", "v2_"):
                for mid in (None, self.mid):
                    with self.subTest(cookie=cookie_version, login=login_version, mid=bool(mid)):
                        cookie = cookie_version + self.cookie
                        login = login_version + self.login
                        session = "v2_" + self.session
                        result = self.project(cookie_token=cookie, session=session, ltoken=login, mid=mid)
                        expected = [("stuid", self.account), ("stoken", session)]
                        if mid:
                            expected.append(("mid", mid))
                        suffix = "_v2" if login_version else ""
                        expected.extend([("ltoken" + suffix, login), ("ltuid" + suffix, self.account)])
                        if login_version and mid:
                            expected.append(("ltmid_v2", mid))
                        suffix = "_v2" if cookie_version else ""
                        expected.extend([("cookie_token" + suffix, cookie), ("account_id" + suffix, self.account)])
                        if cookie_version and mid:
                            expected.append(("account_mid_v2", mid))
                        self.assertEqual(result["cookie_token_name"], "cookie_token" + suffix)
                        self.assertEqual(result["cookie_token"], cookie)
                        self.assertEqual(list(result["cookies"].items()), expected)

    def test_no_cookie_is_native_failure_even_with_other_returned_fields(self):
        for missing in (None, ""):
            with self.subTest(cookie=missing):
                result = self.project(cookie_token=missing, session=self.session, ltoken=self.login, mid=self.mid)
                self.assertIs(type(result), int)
                self.assertEqual(result, -999)
