"""The real-Qt suite runs with the project venv, where ``keyring`` is
installed: saving a test Config must never reach the developer's real
OS keyring (it once deleted the real YouTube OAuth client secret)."""

import keyring


def test_config_save_stays_in_the_in_memory_keyring():
    from config import Config

    assert not hasattr(keyring, "get_keyring"), "the real keyring is loaded"
    import config

    # Config.save only calls the keyring for a change (audit 2026-11-04 W23):
    # start from what a fresh process knows.
    config._keyring_state.clear()
    cfg = Config(yt_oauth_client_secret="kept")
    cfg.save()
    assert keyring.get_password("Whispered", "yt_oauth_client_secret") == "kept"
    cfg.yt_oauth_client_secret = ""
    cfg.save()                           # an emptied secret field: deletes the entry
    assert keyring.get_password("Whispered", "yt_oauth_client_secret") is None
