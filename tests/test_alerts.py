from sniper.ops.alerts import Alerter, settlement_message


def test_win_message():
    row = {"ticker": "KXBTC15M-X", "outcome": "yes", "result": "yes", "filled_cc": 100, "avg_price_pp": 9100,
           "pnl_usd": 0.08}
    assert settlement_message(row, 0.24, 3) == "✅ WON +$0.08 on KXBTC15M-X (1 YES @ 91.0c). Total +$0.24 over 3 trades."


def test_loss_message():
    row = {"ticker": "KXBTC15M-X", "outcome": "no", "result": "yes", "filled_cc": 100, "avg_price_pp": 9300,
           "pnl_usd": -0.94}
    assert settlement_message(row, -0.94, 1) == "❌ LOST -$0.94 on KXBTC15M-X (1 NO @ 93.0c). Total -$0.94 over 1 trade."


def test_empty_env_never_posts():
    assert not Alerter(env={}).configured  # what paper mode uses: log only
    assert Alerter(env={"DISCORD_WEBHOOK_URL": "https://example.invalid/hook"}).configured


async def test_discord_dm_opens_channel_once_then_posts():
    import httpx

    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.headers.get("authorization"), req.content.decode()))
        if req.url.path.endswith("/users/@me/channels"):
            return httpx.Response(200, json={"id": "555"})
        return httpx.Response(200, json={"id": "m"})

    a = Alerter(env={"DISCORD_BOT_TOKEN": "tok", "DISCORD_USER_ID": "42"}, prefix="[prod/live] ",
                transport=httpx.MockTransport(handler))
    assert a.configured
    await a._post("first")
    await a._post("second")
    paths = [c[1] for c in calls]
    assert paths == ["/api/v10/users/@me/channels", "/api/v10/channels/555/messages", "/api/v10/channels/555/messages"]
    assert all(c[2] == "Bot tok" for c in calls)
    assert '"recipient_id":"42"' in calls[0][3].replace(" ", "") and "second" in calls[2][3]


async def test_discord_dm_failure_never_raises():
    import httpx

    a = Alerter(env={"DISCORD_BOT_TOKEN": "bad", "DISCORD_USER_ID": "42"},
                transport=httpx.MockTransport(lambda req: httpx.Response(401, json={})))
    await a._post("hello")  # logged, not raised
    assert a._dm_channel is None
