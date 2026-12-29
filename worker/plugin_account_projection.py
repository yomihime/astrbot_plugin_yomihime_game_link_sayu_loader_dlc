"""Project confirmed issuer references into the native account result shapes."""


def project_cn_account_tokens(account, submitted_mid, *, cookie_token, mid=None, ltoken=None):
    """The domestic response includes legacy aliases even for v2 tokens."""
    if not cookie_token:
        return -999
    alias = mid or submitted_mid
    name = "cookie_token"
    cookies = {"account_id": account, name: cookie_token}
    if cookie_token.startswith("v2_"):
        name = "cookie_token_v2"
        cookies.update(account_id_v2=account, cookie_token_v2=cookie_token)
        if alias:
            cookies["account_mid_v2"] = alias
    if ltoken:
        cookies.update(ltuid=account, ltoken=ltoken)
        if ltoken.startswith("v2_"):
            cookies.update(ltuid_v2=account, ltoken_v2=ltoken)
            if alias:
                cookies["ltmid_v2"] = alias
    return {
        "uid": account,
        "cookie_token": cookie_token,
        "cookie_token_name": name,
        "cookies": cookies,
    }


def project_os_account_tokens(
    mys_id: str,
    current_stoken: str,
    *,
    cookie_token: str | None,
    session: str | None = None,
    ltoken: str | None = None,
    mid: str | None = None,
) -> dict | int:
    """The caller binds the input session and validates every issuer reference."""
    if not cookie_token:
        return -999

    cookies = {"stuid": mys_id, "stoken": session or current_stoken}
    if mid:
        cookies["mid"] = mid
    if ltoken:
        if ltoken.startswith("v2_"):
            cookies.update(ltoken_v2=ltoken, ltuid_v2=mys_id)
            if mid:
                cookies["ltmid_v2"] = mid
        else:
            cookies.update(ltoken=ltoken, ltuid=mys_id)

    cookie_name = "cookie_token_v2" if cookie_token.startswith("v2_") else "cookie_token"
    cookies[cookie_name] = cookie_token
    if cookie_name == "cookie_token_v2":
        cookies["account_id_v2"] = mys_id
        if mid:
            cookies["account_mid_v2"] = mid
    else:
        cookies["account_id"] = mys_id
    return {
        "uid": mys_id,
        "cookie_token": cookie_token,
        "cookie_token_name": cookie_name,
        "cookies": cookies,
    }
