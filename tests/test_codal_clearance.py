from iran_bourse_mcp.codal_limit import detect as cc


def _stage_html() -> str:
    return """
    <html><body>
    <p>لطفا کد امنیتی را وارد کنید</p>
    <form action="/Reports/Confirm.aspx" method="post">
      <input type="hidden" name="ctl00$token" value="abc" />
      <input type="text" name="ctl00$txtCode" />
      <img src="/captcha.ashx?id=1" />
    </form>
    </body></html>
    """


def test_find_stage_requires_form_and_image():
    assert cc.find_stage(_stage_html())["text_field"] == "ctl00$txtCode"
    assert cc.find_stage("<html>captcha only</html>") is None
    assert cc.find_stage(_stage_html().replace("کد امنیتی", "help text")) is None


def test_page_looks_like_captcha_respects_datasource():
    assert cc.page_looks_like_captcha("captcha")
    assert not cc.page_looks_like_captcha('<script>var datasource = {"tracingNo": 1}</script> captcha')


def test_normalize_answer():
    assert cc.normalize_answer("  ab12  ") == "ab12"
    assert cc.normalize_answer("too-long-code") is None
    assert cc.normalize_answer("bad!") is None


def test_field_order():
    stage = cc.find_stage(_stage_html())
    assert cc.field_order(stage, "Xy9") == {"ctl00$token": "abc", "ctl00$txtCode": "Xy9"}
