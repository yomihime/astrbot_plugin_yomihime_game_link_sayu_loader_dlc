"""Project a confirmed overseas account exchange into the native cookie fields."""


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
